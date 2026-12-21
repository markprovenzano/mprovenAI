"""Bounded target-file context reader and catalog-driven drafter failover helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.patcher import PROTECTED_PATH_SEGMENTS
from adapters.dogfood_parts.verifier import _load_catalog
from adapters.model_check import (
    DEFAULT_MODELS_CATALOG_PATH,
    DEFAULT_ROUTERS_CATALOG_PATH,
    DEFAULT_SECRETS_CATALOG_PATH,
)
from adapters.model_check_parts.feedback_routing import resolve_feedback_for_run
from adapters.model_check_parts.loop_fallback import (
    _RESOLVER_CTX_KEYS,
    _resolve_live_usage_snapshot,
    _run_role_with_failover,
)
from adapters.model_check_parts.skill_injection import resolve_dogfood_skill_block
from adapters.model_check_parts.slot_resolution import resolve_slots_with_optional_feedback
from adapters.sandbox import resolve_confined_path
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_MAX_CONTEXT_CHARS = 8192
_DRAFTER_INSTRUCTION = (
    "Emit JSON {'plan': str, 'patches': [...]} for the atomic workspace slice. "
    "When a bounded snapshot shows an existing file, edit that file with "
    "{'path': str, 'action': 'replace', 'old_text': str, 'new_text': str} "
    "using a unique exact old_text anchor that covers complete source line(s) from start to end. "
    "Ordered replace operations on one path apply sequentially in memory before one atomic write. "
    "Use {'path': str, 'action': 'write', 'content': str} when the snapshot marks pending creation."
)
_TRUNC_MARKER = "\n...[truncated]"
_CFG_PASS_KEYS = (
    "drafter_slot_id",
    "checker_slot_id",
    "goal",
    "checker_goal",
    "model_capabilities",
    "onboarding_profiles",
    "secret_resolver",
    "preferred_secret_backend",
    "env_getter",
    "http_transport",
    "probe_transport",
)


def _truncate_text(text: str, budget: int) -> tuple[str, bool]:
    """Bound ``text`` to ``budget`` characters, appending a truncation marker when trimmed."""
    if len(text) <= budget:
        return text, False
    if budget < len(_TRUNC_MARKER):
        return text[:budget], True
    return text[: max(0, budget - len(_TRUNC_MARKER))] + _TRUNC_MARKER, True


def _validate_target_read_path(
    root: Path, candidate: str | Path
) -> tuple[Path | None, str | None, str | None]:
    """Verify ``candidate`` stays inside ``root`` and outside protected ``.git/`` paths."""
    raw = str(candidate)
    resolved, err = resolve_confined_path(root, raw, label="target_file")
    if err is not None or resolved is None:
        return None, None, err or f"target_file: invalid workspace path ({raw!r})"
    rel = resolved.relative_to(root)
    if any(p.lower() in PROTECTED_PATH_SEGMENTS for p in (*Path(raw).parts, *rel.parts)):
        return None, None, f"target_file: protected repository metadata path blocked ({raw!r})"
    if not rel.parts:
        return None, None, "target_file: required a file path inside workspace root"
    if resolved.exists() and resolved.is_dir():
        return None, None, f"target_file: directory path blocked ({rel.as_posix()!r})"
    return resolved, rel.as_posix(), None


def _read_bounded_file_text(target: Path, max_chars: int) -> tuple[str, bool]:
    """Read UTF-8 text from ``target`` bounded to ``max_chars`` characters."""
    byte_cap = max(max_chars * 4 + 64, 4096)
    with target.open("rb") as handle:
        raw_bytes = handle.read(byte_cap + 1)
    exceeded = len(raw_bytes) > byte_cap
    decoded = raw_bytes[:byte_cap].decode("utf-8", errors="replace")
    clipped, trimmed = _truncate_text(decoded, max_chars)
    if exceeded and not trimmed:
        clipped, _ = _truncate_text(decoded + " ", max_chars)
        return clipped, True
    return clipped, trimmed or exceeded


def _read_single_target_entry(
    root: Path, raw_path: str, *, seen: set[str], remaining_chars: int
) -> tuple[dict[str, Any] | None, str | None, str | None, bool]:
    """Validate and read one target file inside ``root``, returning entry, block, error, trunc."""
    resolved, rel_posix, err = _validate_target_read_path(root, raw_path)
    if err is not None or resolved is None or rel_posix is None:
        return None, None, err or f"target_file: blocked ({raw_path!r})", False
    if rel_posix in seen:
        return None, None, None, False
    seen.add(rel_posix)
    if not resolved.exists():
        entry = {"path": rel_posix, "exists": False, "truncated": False, "content": ""}
        return entry, f"--- Target file: {rel_posix} (pending creation) ---", None, False
    try:
        snippet, file_trunc = _read_bounded_file_text(resolved, max(remaining_chars, 0))
    except OSError as exc:
        return None, None, f"target_file: read failed ({rel_posix!r}: {type(exc).__name__})", False
    entry = {"path": rel_posix, "exists": True, "truncated": file_trunc, "content": snippet}
    return entry, f"--- Target file: {rel_posix} ---\n{snippet}", None, file_trunc


def collect_target_file_context(
    workspace_root: Path | str,
    target_files: Sequence[str | Path],
    *,
    max_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
) -> dict[str, Any]:
    """Read bounded, workspace-confined, secret/PII-redacted snapshots of ``target_files``."""
    root_path = Path(workspace_root)
    if not root_path.exists() or not root_path.is_dir():
        empty = {
            "context_text": "",
            "files": [],
            "included_files": [],
            "blocked_paths": [str(p) for p in target_files],
            "violations": [f"workspace_root: unavailable ({workspace_root})"],
            "truncated": False,
            "total_chars": 0,
        }
        return dict(redact_payload_values(empty, redact_pii=True))
    resolved_root, budget = root_path.resolve(), max(0, int(max_chars))
    files, blocks, blocked_paths, violations = [], [], [], []
    seen: set[str] = set()
    truncated, used_chars = False, 0
    for item in target_files:
        raw_path = str(item)
        entry, block, err, file_trunc = _read_single_target_entry(
            resolved_root, raw_path, seen=seen, remaining_chars=max(0, budget - used_chars)
        )
        if err is not None:
            blocked_paths.append(raw_path)
            violations.append(err)
            continue
        if entry is None or block is None:
            continue
        truncated = truncated or file_trunc
        files.append(entry)
        blocks.append(block)
        used_chars += len(block) + 2
    combined, total_trimmed = _truncate_text("\n\n".join(blocks), budget)
    payload: dict[str, Any] = {
        "context_text": combined,
        "files": files,
        "included_files": [str(f["path"]) for f in files],
        "blocked_paths": blocked_paths,
        "violations": violations,
        "truncated": truncated or total_trimmed,
        "total_chars": len(combined),
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def _build_drafter_input(ctx: Mapping[str, Any], cfg: Mapping[str, Any] | None = None) -> str:
    """Assemble drafter user input with active skill contracts, target context, and repair notes."""
    parts = [f"Task:\n{ctx['task']}", f"Attempt: {ctx['attempt']}/{ctx['max_attempts']}"]
    if skill_block := resolve_dogfood_skill_block(ctx, cfg):
        parts.append(skill_block)
    if target_ctx := str(ctx.get("target_file_context", "")).strip():
        parts.append(f"Bounded target file snapshots:\n{target_ctx}")
    if prev := str(ctx.get("previous_failure_summary", "")).strip():
        parts.append(f"Previous deterministic verification summary to repair:\n{prev}")
    return "\n\n".join(parts)


def _build_failover_context(
    input_text: str,
    cfg: Mapping[str, Any],
    *,
    models: Mapping[str, Any],
    routers: Mapping[str, Any] | None,
    secrets: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Assemble the catalog execution context expected by ``loop_fallback`` helpers."""
    raw_ovr = cfg.get("drafter_overrides")
    return {
        "prompt": _DRAFTER_INSTRUCTION,
        "input_text": input_text,
        "checker_prompt": "",
        "loaded_models": models,
        "loaded_routers": routers,
        "secrets_catalog": secrets,
        "drafter_overrides": raw_ovr if isinstance(raw_ovr, Mapping) else None,
        "checker_overrides": None,
        "expect_step_decision": True,
        "probe_first": bool(cfg.get("probe_first", False)),
        "auto_probe": bool(cfg.get("auto_probe", False)),
        "allowed_model_statuses": cfg.get("allowed_model_statuses", ("active", "planned")),
        "prefer_distinct_checker": bool(cfg.get("prefer_distinct_checker", True)),
        "enable_fault_attribution": bool(cfg.get("enable_fault_attribution", False)),
        "environment": str(cfg.get("environment", "local")),
        **{key: cfg.get(key) for key in _CFG_PASS_KEYS},
    }


def draft_with_catalog_failover(ctx: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Draft candidate plan and patches using catalog routing, auto-probe, and failover."""
    models = _load_catalog(cfg.get("models_catalog"), DEFAULT_MODELS_CATALOG_PATH)
    routers = _load_catalog(cfg.get("routers_catalog"), DEFAULT_ROUTERS_CATALOG_PATH) or None
    secrets = _load_catalog(cfg.get("secrets_catalog"), DEFAULT_SECRETS_CATALOG_PATH) or None
    exec_ctx = _build_failover_context(
        _build_drafter_input(ctx, cfg), cfg, models=models, routers=routers, secrets=secrets
    )
    working_usage, auto_probed, resolved_backends = _resolve_live_usage_snapshot(
        cfg.get("usage_snapshot"), models, exec_ctx
    )
    exec_ctx["resolved_secret_backends"] = resolved_backends
    active_feedback = resolve_feedback_for_run(
        routing_feedback=cfg.get("routing_feedback"),
        routing_feedback_path=cfg.get("routing_feedback_path"),
        auto_probe=exec_ctx["auto_probe"],
        drafter_slot_id=exec_ctx["drafter_slot_id"],
        checker_slot_id=exec_ctx["checker_slot_id"],
    )
    exec_ctx["routing_feedback"] = active_feedback
    try:
        initial_drafter, _, routing_summary = resolve_slots_with_optional_feedback(
            drafter_slot_id=exec_ctx["drafter_slot_id"],
            checker_slot_id=exec_ctx["checker_slot_id"],
            models_catalog=models,
            routers_catalog=routers,
            usage_snapshot=working_usage,
            feedback=active_feedback,
            prefer_distinct_checker=exec_ctx["prefer_distinct_checker"],
            resolver_kwargs={key: exec_ctx[key] for key in _RESOLVER_CTX_KEYS},
        )
    except ValueError as exc:
        return {
            "error": str(redact_payload_values({"e": str(exc)}, redact_pii=True)["e"]),
            "drafter_slot_id": None,
            "attempted_models": [],
            "failover_occurred": False,
            "auto_probed": auto_probed,
            "routing_feedback_applied": False,
        }
    state: dict[str, Any] = {
        "routing": routing_summary,
        "working_usage": working_usage,
        "failed_slots": set(),
        "attempted_models": [],
        "failover_occurred": False,
        "active_drafter_id": None,
        "checker_input": "",
    }
    active_slot, report = _run_role_with_failover("drafter", initial_drafter, state, exec_ctx)
    meta: dict[str, Any] = {
        "drafter_slot_id": active_slot,
        "attempted_models": list(state["attempted_models"]),
        "failover_occurred": bool(state["failover_occurred"]),
        "auto_probed": auto_probed,
        "routing_feedback_applied": bool(routing_summary.get("routing_feedback_applied", False)),
        **{k: int(report.get(k) or 0) for k in ("input_tokens", "output_tokens", "latency_ms")},
        "estimated_cost_usd": float(report.get("estimated_cost_usd") or 0.0),
    }
    if report.get("status") != "ok":
        raw_err = str(report.get("error", {}).get("message", "drafter failed"))
        return {"error": str(redact_payload_values({"e": raw_err}, redact_pii=True)["e"]), **meta}
    if isinstance(parsed := report.get("parsed_json"), Mapping):
        return {**dict(parsed), **meta}
    return {"error": "drafter emitted non-JSON output", **meta}


__all__ = [
    "DEFAULT_MAX_CONTEXT_CHARS",
    "collect_target_file_context",
    "draft_with_catalog_failover",
]
