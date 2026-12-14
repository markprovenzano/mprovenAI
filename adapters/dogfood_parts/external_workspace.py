"""External low-stakes workspace catalog anchoring, verification, and trajectory logging.

Keeps catalog and schema reads anchored on ``catalog_root`` (defaulting to the
``mprovenAI`` repository root when ``--external-workspace`` is enabled or when
``--workspace`` lacks ``catalogs/``) while confining target scans, compilation,
and optional unit tests strictly inside ``workspace_root``.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.gate_loop import _resolve_loop_harness_profile
from adapters.model_check_parts.telemetry_log import append_trajectory_jsonl
from adapters.sandbox import SandboxPolicy, resolve_confined_path, run_sandboxed_command
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import scan_text_for_pii, scan_text_for_secrets
from mprovenAI.harness.runtime_policy import build_trajectory_record, redact_payload_values

MPROVENAI_REPO_ROOT = Path(__file__).resolve().parents[2]
_CATALOG_KEYS = (
    "models",
    "routers",
    "secrets",
    "harnesses",
    "resilience",
    "tools",
    "model_capabilities",
    "onboarding_profiles",
)
_ANCHORED_CATALOG_MAP = tuple(
    (f"{k}_catalog" if k in {"models", "routers", "secrets"} else k, k)
    for k in ("models", "routers", "secrets", "model_capabilities", "onboarding_profiles")
)


def _supports_keyword(func: Callable[..., Any], name: str) -> bool:
    """Return True when ``func`` accepts keyword argument ``name`` or ``**kwargs``."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return True
    kw_kinds = (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or (p.name == name and p.kind in kw_kinds)
        for p in params
    )


def merge_supported_checker_kwargs(
    runner: Callable[..., Any],
    call_kwargs: dict[str, Any],
    anchored_catalogs: Mapping[str, Any],
) -> dict[str, Any]:
    """Attach ``expect_audit_verdict`` and anchored catalogs accepted by ``runner``."""
    merged = dict(call_kwargs)
    if _supports_keyword(runner, "expect_audit_verdict"):
        merged.setdefault("expect_audit_verdict", True)
    for key, val in anchored_catalogs.items():
        if key not in merged and _supports_keyword(runner, key):
            merged[key] = val
    return merged


def resolve_catalog_root(
    workspace_root: Path | str,
    *,
    external_workspace: bool = False,
    catalog_root: Path | str | None = None,
) -> Path:
    """Resolve the repository root anchoring ``catalogs/`` for dogfood execution."""
    if catalog_root is not None:
        candidate = Path(catalog_root).resolve()
        if (candidate / "catalogs").is_dir():
            return candidate
        if (candidate / "models.json").exists() or (candidate / "models").is_dir():
            return candidate.parent
        return candidate
    if external_workspace:
        return MPROVENAI_REPO_ROOT
    resolved_ws = Path(workspace_root).resolve()
    if (resolved_ws / "catalogs").is_dir():
        return resolved_ws
    return MPROVENAI_REPO_ROOT


def build_dogfood_result(
    status: str, summary: str, attempts: list[dict[str, Any]], max_attempts: int, **extra: Any
) -> dict[str, Any]:
    """Assemble and redact the canonical UI-ready dogfood builder result payload."""
    verif, verdict = extra.get("verification"), extra.get("checker_verdict")
    v_route = verdict.get("routing") if isinstance(verdict, Mapping) else {}
    fb_applied = any(isinstance(a, Mapping) and a.get("routing_feedback_applied") for a in attempts)
    fb_applied = fb_applied or bool(
        isinstance(v_route, Mapping) and v_route.get("routing_feedback_applied")
    )
    payload: dict[str, Any] = {
        "status": status,
        "summary": summary,
        "attempts": attempts,
        "changed_files": list(extra.get("changed_files", ())),
        "verification": dict(verif) if isinstance(verif, Mapping) else None,
        "checker_verdict": dict(verdict) if isinstance(verdict, Mapping) else None,
        "routing_feedback_applied": fb_applied,
        "approval_required": True,
        "catalogs_mutated": False,
        "dry_run": bool(extra.get("dry_run", False)),
        "external_workspace": bool(extra.get("external_workspace", False)),
        "rolled_back": bool(extra.get("rolled_back", False)),
        "max_attempts": max_attempts,
        "diff_preview": str(extra.get("diff_preview", "")),
        "trajectory_log_path": extra.get("trajectory_log_path"),
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def resolve_catalog_paths(catalog_root: Path) -> dict[str, Path]:
    """Build absolute catalog and schema paths anchored under ``catalog_root``."""
    cat = catalog_root / "catalogs"
    return {
        "catalogs_dir": cat,
        **{k: cat / f"{k}.json" for k in _CATALOG_KEYS},
        "rl_trajectory_schema": cat / "schemas" / "rl_trajectory_record.json",
    }


def load_anchored_catalogs(
    catalog_root: Path, existing: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Load catalog mappings anchored on ``catalog_root`` for keys omitted in ``existing``."""
    paths = resolve_catalog_paths(catalog_root)
    present = existing if isinstance(existing, Mapping) else {}
    anchored: dict[str, Any] = {
        "harnesses_catalog_path": paths["harnesses"],
        "trajectory_schema_path": paths["rl_trajectory_schema"],
    }
    for kwarg_name, path_key in _ANCHORED_CATALOG_MAP:
        if present.get(kwarg_name) is not None:
            continue
        loaded, err = load_catalog_payload(paths[path_key])
        if err is None and isinstance(loaded, Mapping):
            anchored[kwarg_name] = loaded
    return anchored


def prepare_dogfood_catalog_context(
    workspace_root: Path | str,
    *,
    external_workspace: bool = False,
    catalog_root: Path | str | None = None,
    existing_model_cfg: Mapping[str, Any] | None = None,
) -> tuple[Path, dict[str, Path], dict[str, Any]]:
    """Resolve ``catalog_root``, anchored catalog paths, and preloaded catalog mappings."""
    root = resolve_catalog_root(
        workspace_root, external_workspace=external_workspace, catalog_root=catalog_root
    )
    return root, resolve_catalog_paths(root), load_anchored_catalogs(root, existing_model_cfg)


def scan_changed_files_for_sensitive_data(
    workspace_root: Path, changed_files: Sequence[str]
) -> dict[str, Any]:
    """Run workspace-confined secret and PII pattern scans across modified or created files."""
    findings, violations, scanned = [], [], 0
    for rel in changed_files:
        resolved, err = resolve_confined_path(workspace_root, str(rel), label="secret_pii_scan")
        if err is not None or resolved is None:
            violations.append(err or f"secret_pii_scan: invalid workspace path ({rel!r})")
            continue
        if not resolved.exists() or not resolved.is_file():
            continue
        scanned += 1
        text = resolved.read_bytes().decode("utf-8", errors="replace")
        labels = [
            *(f"secret:{lbl}" for lbl in scan_text_for_secrets(text)),
            *(f"pii:{lbl}" for lbl in scan_text_for_pii(text)),
        ]
        if labels:
            findings.append(f"HIT secret_pii_scan: {rel} matched {', '.join(labels)}")
    base: dict[str, Any] = {
        "stdout": "",
        "stderr": "",
        "policy_violations": violations,
        "duration_ms": 0,
        "findings": findings,
    }
    if violations:
        return {**base, "status": "blocked", "returncode": None}
    if findings:
        return {**base, "status": "failed", "returncode": 1, "stderr": "\n".join(findings)}
    return {**base, "status": "ok", "returncode": 0, "stdout": f"PASS secret_pii_scan ({scanned})"}


def collect_changed_python_files(
    workspace_root: Path, changed_files: Sequence[str]
) -> tuple[list[str], list[str]]:
    """Return workspace-relative existing ``.py`` files among ``changed_files`` and any errors."""
    root, py_files, violations = workspace_root.resolve(), [], []
    for raw in changed_files:
        text = str(raw).strip()
        if not text.lower().endswith(".py"):
            continue
        resolved, err = resolve_confined_path(root, text, label="compileall")
        if err is not None or resolved is None:
            violations.append(err or f"compileall: invalid workspace path ({text!r})")
            continue
        if resolved.exists() and resolved.is_file():
            rel_posix = resolved.relative_to(root).as_posix()
            if rel_posix not in py_files:
                py_files.append(rel_posix)
    return py_files, violations


def run_external_workspace_checks(  # noqa: PLR0913
    root: Path,
    policy: SandboxPolicy,
    *,
    executable: str,
    changed_files: Sequence[str],
    run_tests_enabled: bool,
    unittest_argv: Sequence[str] | None,
    test_targets: Sequence[str],
    sb_kwargs: Mapping[str, Any],
    unittest_cmd_builder: Callable[..., tuple[list[str], tuple[str, ...]]],
) -> dict[str, dict[str, Any]]:
    """Execute lightweight confined verification for external low-stakes workspaces."""
    checks: dict[str, dict[str, Any]] = {
        "secret_pii_scan": scan_changed_files_for_sensitive_data(root, changed_files)
    }
    py_files, py_violations = collect_changed_python_files(root, changed_files)
    if py_violations:
        checks["compileall"] = {
            "status": "blocked",
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "policy_violations": py_violations,
            "duration_ms": 0,
        }
    elif py_files:
        argv = [executable, "-m", "compileall", "-q", *py_files]
        checks["compileall"] = run_sandboxed_command(
            argv, policy, cwd=root, path_args=tuple(py_files), **sb_kwargs
        )
    if run_tests_enabled and (root / "tests").is_dir():
        t_argv, t_paths = unittest_cmd_builder(
            executable, unittest_argv=unittest_argv, test_targets=test_targets
        )
        checks["unittest"] = run_sandboxed_command(
            t_argv, policy, cwd=root, path_args=t_paths, **sb_kwargs
        )
    return checks


def _collect_dogfood_models(result: Mapping[str, Any]) -> tuple[str | None, list[str]]:
    """Extract last selected drafter slot and unique attempted slots from a dogfood report."""
    selected: str | None = None
    attempted: list[str] = []
    for entry in result.get("attempts") or ():
        if not isinstance(entry, Mapping):
            continue
        if isinstance(entry.get("drafter_slot_id"), str) and entry["drafter_slot_id"].strip():
            selected = entry["drafter_slot_id"].strip()
        raw_models = entry.get("attempted_models")
        if isinstance(raw_models, Sequence) and not isinstance(raw_models, str | bytes):
            attempted.extend(c for m in raw_models if (c := str(m).strip()) and c not in attempted)
    return selected, attempted


def synthesize_dogfood_trajectory(
    result: Mapping[str, Any], *, harness_id: str, catalog_root: Path
) -> dict[str, Any]:
    """Build a schema-valid redacted summary ``rl_trajectory_record`` for a dogfood run."""
    profile = _resolve_loop_harness_profile(
        harness_id, resolve_catalog_paths(catalog_root)["harnesses"]
    )
    status_str = str(result.get("status", "blocked"))
    is_ready = status_str == "ready_for_approval"
    reward = 1.0 if is_ready else (-0.5 if status_str == "disagreement_flagged" else -1.0)
    selected_model, attempted_models = _collect_dogfood_models(result)
    raw_verif = result.get("verification")
    verif: Mapping[str, Any] = raw_verif if isinstance(raw_verif, Mapping) else {}
    stages = ["draft", "patch", "verify"]
    if isinstance(result.get("checker_verdict"), Mapping):
        stages.append("diff_review")
    attempts = result.get("attempts")
    return build_trajectory_record(
        profile=profile,
        step_name="dogfood_builder_loop",
        phase_before="DOGFOOD_DRAFT",
        phase_after="READY_FOR_APPROVAL" if is_ready else None,
        status="reviewed" if is_ready else "blocked",
        reward_signal=reward,
        stages_executed=stages,
        failure_ids=[str(i).strip() for i in (verif.get("failed_checks") or ()) if str(i).strip()],
        latency_ms=int(verif.get("duration_ms", 0) or 0),
        selected_model_id=selected_model,
        estimated_cost_usd=0.0,
        attempt_count=max(1, len(attempts) if isinstance(attempts, Sequence) else 1),
        attempted_models=attempted_models,
        redact_pii=True,
    )


def record_dogfood_trajectory(
    result: dict[str, Any],
    trajectory_log_path: Path | str | None,
    *,
    harness_id: str,
    catalog_root: Path,
) -> dict[str, Any]:
    """Append checker or synthesized trajectory to ``trajectory_log_path`` when requested."""
    if trajectory_log_path is None:
        result.setdefault("trajectory_log_path", None)
        return result
    verdict = result.get("checker_verdict")
    raw = verdict.get("rl_trajectory_record") if isinstance(verdict, Mapping) else None
    record = (
        dict(raw)
        if isinstance(raw, Mapping) and raw
        else synthesize_dogfood_trajectory(result, harness_id=harness_id, catalog_root=catalog_root)
    )
    paths = resolve_catalog_paths(catalog_root)
    result["trajectory_log_path"] = append_trajectory_jsonl(
        trajectory_log_path,
        record,
        schema_path=paths["rl_trajectory_schema"],
        catalogs_dir=paths["catalogs_dir"],
    )
    return result


__all__ = [
    "MPROVENAI_REPO_ROOT",
    "build_dogfood_result",
    "collect_changed_python_files",
    "load_anchored_catalogs",
    "merge_supported_checker_kwargs",
    "prepare_dogfood_catalog_context",
    "record_dogfood_trajectory",
    "resolve_catalog_paths",
    "resolve_catalog_root",
    "run_external_workspace_checks",
    "scan_changed_files_for_sensitive_data",
    "synthesize_dogfood_trajectory",
]
