"""Sandboxed zero-token deterministic verification runner for the dogfood builder loop.

Routes every ``run_gates`` and ``unittest`` subprocess invocation strictly through
``adapters.sandbox.run_sandboxed_command`` and extracts compact, plain-English,
secret- and PII-redacted failure summaries for repair prompts and UI status cards.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.external_workspace import run_external_workspace_checks
from adapters.model_check import DEFAULT_HARNESSES_CATALOG_PATH
from adapters.sandbox import (
    DEFAULT_TOOLS_CATALOG_PATH,
    SandboxPolicy,
    SandboxProcessRunner,
    build_sandbox_policy_from_catalog,
    run_sandboxed_command,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_HARNESS_ID = "dev"
DEFAULT_RESILIENCE_CATALOG_PATH = Path("catalogs/resilience.json")
DEFAULT_MAX_FAILURE_LINES = 12
DEFAULT_MAX_SUMMARY_CHARS = 1200

_FAILURE_MARKERS: tuple[str, ...] = (
    "HIT ",
    "FAIL:",
    "ERROR:",
    "FAILED (",
    "AssertionError",
    "SyntaxError",
    "ImportError",
    "ModuleNotFoundError",
    "TypeError",
    "ValueError",
    "Traceback",
)


def build_dogfood_sandbox_policy(  # noqa: PLR0913
    workspace_root: Path | str,
    *,
    python_executable: str | None = None,
    allowed_executables: Sequence[str] | None = None,
    tools_catalog: Mapping[str, Any] | None = None,
    tools_catalog_path: Path = DEFAULT_TOOLS_CATALOG_PATH,
    timeout_seconds: float | None = None,
) -> SandboxPolicy:
    """Construct a catalog-backed ``SandboxPolicy`` scoped to ``workspace_root``."""
    executable = python_executable or sys.executable
    executables = tuple(allowed_executables) if allowed_executables is not None else (executable,)
    return build_sandbox_policy_from_catalog(
        workspace_root,
        allowed_executables=executables,
        tools_catalog=tools_catalog,
        tools_catalog_path=tools_catalog_path,
        timeout_seconds=timeout_seconds,
    )


def _select_check_output_text(result: Mapping[str, Any]) -> str:
    """Select sanitized output text when injection flags fired, else combined stdout/stderr."""
    scan = result.get("untrusted_output_scan")
    if isinstance(scan, Mapping) and scan.get("safe") is False:
        sanitized = str(scan.get("sanitized_text", "")).strip()
        if sanitized:
            return sanitized
    parts = [str(result.get(key, "")).strip() for key in ("stdout", "stderr")]
    return "\n".join(part for part in parts if part)


def _extract_high_signal_lines(text: str, max_lines: int) -> list[str]:
    """Extract high-signal gate or unittest failure lines, falling back to trailing lines."""
    raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not raw_lines:
        return []
    matched = [line for line in raw_lines if any(marker in line for marker in _FAILURE_MARKERS)]
    selected = matched[:max_lines] if matched else raw_lines[-min(max_lines, len(raw_lines)) :]
    return list(dict.fromkeys(selected))


def _summarize_single_check_failure(
    name: str,
    result: Mapping[str, Any],
    max_lines: int,
) -> str:
    """Render one failed sandboxed check result into a concise plain-English sentence."""
    status = str(result.get("status", "error"))
    if status == "blocked":
        violations = [str(v) for v in result.get("policy_violations", []) if str(v).strip()]
        detail = "; ".join(violations[:max_lines]) or "sandbox policy blocked execution"
        return f"{name} blocked by sandbox policy: {detail}"
    if status == "timeout" or bool(result.get("timed_out")):
        return f"{name} exceeded the catalog sandbox timeout ceiling."
    returncode = result.get("returncode")
    output_text = _select_check_output_text(result)
    lines = _extract_high_signal_lines(output_text, max_lines)
    detail = " | ".join(lines) if lines else "command exited with a non-zero status"
    return f"{name} failed (exit {returncode}): {detail}"


def extract_failure_summary(
    check_results: Mapping[str, Mapping[str, Any]],
    *,
    max_lines: int = DEFAULT_MAX_FAILURE_LINES,
    max_chars: int = DEFAULT_MAX_SUMMARY_CHARS,
) -> str:
    """Build a compact, plain-English, redacted failure summary across sandboxed checks."""
    segments: list[str] = []
    for name, result in check_results.items():
        if str(result.get("status", "")) == "ok":
            continue
        segments.append(_summarize_single_check_failure(name, result, max_lines))
    if not segments:
        return ""
    joined = "\n".join(segments)
    if len(joined) > max_chars:
        joined = joined[: max(0, max_chars - 16)] + "\n...[truncated]"
    redacted = redact_payload_values({"failure_summary": joined}, redact_pii=True)
    return str(redacted["failure_summary"])


def _build_verification_extra_env(workspace_root: Path) -> dict[str, str]:
    """Construct scrubbed PYTHONPATH and UTF-8 overrides for confined Python checks."""
    src_dir = workspace_root.resolve() / "src"
    extra: dict[str, str] = {"PYTHONUTF8": "1"}
    if src_dir.is_dir():
        extra["PYTHONPATH"] = str(src_dir)
    else:
        existing = os.environ.get("PYTHONPATH", "").strip()
        if existing:
            extra["PYTHONPATH"] = existing
    return extra


def _build_gates_command(
    python_executable: str,
    *,
    gates_argv: Sequence[str] | None,
    changed_files: Sequence[str],
    scoped_gates: bool,
) -> list[str]:
    """Assemble the argv list for deterministic zero-token gate execution."""
    if gates_argv is not None:
        return list(gates_argv)
    argv = [python_executable, "-m", "mprovenAI.harness.run_gates"]
    clean_files = [str(f).strip() for f in changed_files if str(f).strip()]
    if scoped_gates and clean_files:
        argv.extend(["--changed-files", *clean_files])
    return argv


def _build_unittest_command(
    python_executable: str,
    *,
    unittest_argv: Sequence[str] | None,
    test_targets: Sequence[str],
) -> tuple[list[str], tuple[str, ...]]:
    """Assemble the argv list and confined path arguments for targeted unittest runs."""
    if unittest_argv is not None:
        return list(unittest_argv), ()
    clean_targets = [str(t).strip() for t in test_targets if str(t).strip()]
    if clean_targets:
        path_args = tuple(
            target
            for target in clean_targets
            if "/" in target or "\\" in target or target.endswith(".py")
        )
        return [python_executable, "-m", "unittest", "-v", *clean_targets], path_args
    return [python_executable, "-m", "unittest", "discover", "-s", "tests", "-v"], ()


def _derive_overall_status(checks: Mapping[str, Mapping[str, Any]]) -> tuple[bool, str, list[str]]:
    """Compute overall passed flag, status token, and failed check names."""
    failed = [name for name, res in checks.items() if str(res.get("status", "")) != "ok"]
    if not failed:
        return True, "passed", []
    statuses = {str(checks[name].get("status", "error")) for name in failed}
    if "blocked" in statuses:
        return False, "blocked", failed
    if "timeout" in statuses:
        return False, "timeout", failed
    return False, "failed", failed


def run_dogfood_verification(  # noqa: PLR0913
    workspace_root: Path | str,
    *,
    sandbox_policy: SandboxPolicy | None = None,
    python_executable: str | None = None,
    test_targets: Sequence[str] = (),
    changed_files: Sequence[str] = (),
    scoped_gates: bool = False,
    external_workspace: bool = False,
    run_gates_enabled: bool = True,
    run_tests_enabled: bool = True,
    gates_argv: Sequence[str] | None = None,
    unittest_argv: Sequence[str] | None = None,
    tools_catalog: Mapping[str, Any] | None = None,
    tools_catalog_path: Path = DEFAULT_TOOLS_CATALOG_PATH,
    timeout_seconds: float | None = None,
    source_env: Mapping[str, str] | None = None,
    process_runner: SandboxProcessRunner | None = None,
) -> dict[str, Any]:
    """Run gates and targeted unit tests strictly through ``run_sandboxed_command``."""
    root, executable = Path(workspace_root), python_executable or sys.executable
    policy = sandbox_policy or build_dogfood_sandbox_policy(
        root,
        python_executable=executable,
        tools_catalog=tools_catalog,
        tools_catalog_path=tools_catalog_path,
        timeout_seconds=timeout_seconds,
    )
    sb_kw: dict[str, Any] = {
        "timeout_seconds": timeout_seconds,
        "source_env": source_env,
        "extra_env": _build_verification_extra_env(root),
        "process_runner": process_runner,
    }
    if external_workspace:
        checks = run_external_workspace_checks(
            root,
            policy,
            executable=executable,
            changed_files=changed_files,
            run_tests_enabled=run_tests_enabled,
            unittest_argv=unittest_argv,
            test_targets=test_targets,
            sb_kwargs=sb_kw,
            unittest_cmd_builder=_build_unittest_command,
        )
    else:
        checks = {}
        if run_gates_enabled:
            g_argv = _build_gates_command(
                executable,
                gates_argv=gates_argv,
                changed_files=changed_files,
                scoped_gates=scoped_gates,
            )
            p_args = tuple(changed_files) if scoped_gates else ()
            checks["gates"] = run_sandboxed_command(
                g_argv, policy, cwd=root, path_args=p_args, **sb_kw
            )
        if run_tests_enabled:
            t_argv, t_paths = _build_unittest_command(
                executable, unittest_argv=unittest_argv, test_targets=test_targets
            )
            checks["unittest"] = run_sandboxed_command(
                t_argv, policy, cwd=root, path_args=t_paths, **sb_kw
            )

    passed, status, failed_checks = _derive_overall_status(checks)
    failure_summary = extract_failure_summary(checks)
    total_ms = sum(int(res.get("duration_ms", 0)) for res in checks.values())
    if passed:
        executed_names = ", ".join(checks.keys()) or "verification"
        summary = f"All deterministic verification checks passed ({executed_names})."
    else:
        summary = (
            f"Deterministic verification reported failures in {', '.join(failed_checks)}. "
            f"{failure_summary}"
        ).strip()

    report: dict[str, Any] = {
        "passed": passed,
        "status": status,
        "summary": summary,
        "failure_summary": failure_summary,
        "failed_checks": failed_checks,
        "checks": checks,
        "duration_ms": total_ms,
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def _pos_int(val: Any) -> int | None:
    """Return ``val`` as a non-negative integer when valid, else None."""
    return int(val) if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else None


def _load_catalog(supplied: Mapping[str, Any] | None, path: Path) -> Mapping[str, Any]:
    """Return ``supplied`` mapping or load ``path`` from a file or shard directory."""
    if isinstance(supplied, Mapping):
        return supplied
    loaded, err = load_catalog_payload(path)
    return loaded if err is None and isinstance(loaded, Mapping) else {}


def _find_entry(cat: Mapping[str, Any], key: str, id_field: str, target: str) -> Mapping[str, Any]:
    """Locate one entry matching ``target`` inside ``cat[key]``, or empty dict."""
    raw = cat.get(key)
    for item in raw if isinstance(raw, list) else ():
        if isinstance(item, Mapping) and str(item.get(id_field, "")) == target:
            return item
    return {}


def resolve_dogfood_retry_cap(  # noqa: PLR0913
    *,
    max_retries: int | None = None,
    harness_id: str = DEFAULT_HARNESS_ID,
    resilience_policy_id: str | None = None,
    resilience_policy: Mapping[str, Any] | None = None,
    resilience_catalog: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    resilience_catalog_path: Path = DEFAULT_RESILIENCE_CATALOG_PATH,
    harnesses_catalog_path: Path = DEFAULT_HARNESSES_CATALOG_PATH,
) -> int:
    """Resolve bounded self-repair retry cap dynamically from policy overrides or catalogs."""
    if (explicit := _pos_int(max_retries)) is not None:
        return explicit
    if isinstance(resilience_policy, Mapping):
        pol = _pos_int(resilience_policy.get("max_retries"))
        if pol is not None:
            return pol
    if isinstance(resilience_policy_id, str) and resilience_policy_id.strip():
        res = _load_catalog(resilience_catalog, resilience_catalog_path)
        entry = _find_entry(res, "resilience", "policy_id", resilience_policy_id.strip())
        val = _pos_int(entry.get("max_retries"))
        if val is not None:
            return val
    harnesses = _load_catalog(harnesses_catalog, harnesses_catalog_path)
    profile = _find_entry(harnesses, "harnesses", "harness_id", harness_id)
    thresh = _pos_int(profile.get("loop_detection_threshold"))
    return thresh - 1 if thresh is not None and thresh >= 1 else 1


__all__ = [
    "DEFAULT_HARNESS_ID",
    "DEFAULT_MAX_FAILURE_LINES",
    "DEFAULT_MAX_SUMMARY_CHARS",
    "DEFAULT_RESILIENCE_CATALOG_PATH",
    "build_dogfood_sandbox_policy",
    "extract_failure_summary",
    "resolve_dogfood_retry_cap",
    "run_dogfood_verification",
]
