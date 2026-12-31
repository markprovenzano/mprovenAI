"""Persistent runtime exclusions, retired clearances, and sweep cooldown synchronization."""

from __future__ import annotations

import json
import statistics
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.model_check_parts.fault_classification import (
    INTERNAL_FAULT_CLASSES,
    is_non_chat_endpoint_error,
)
from adapters.model_check_parts.reports import _ensure_safe_output_path
from mprovenAI.harness.runtime_policy import redact_payload_values

_HTTP_NOT_FOUND = 404


def exclusion_key(provider: str, upstream_model: str) -> str:
    """Build canonical lowercase key ``provider|upstream_model``."""
    return f"{provider.strip().lower()}|{upstream_model.strip().lower()}"


def parse_runtime_exclusions(raw: Any) -> dict[str, dict[str, Any]]:
    """Normalize persisted ``runtime_exclusions`` entries from explore state."""
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for key, val in raw.items():
        if not isinstance(val, Mapping):
            continue
        prov = str(val.get("provider") or "").strip()
        up = str(val.get("upstream_model") or "").strip()
        canon_key = exclusion_key(prov, up) if prov and up else str(key).strip().lower()
        if canon_key:
            cleaned[canon_key] = {
                "provider": prov,
                "upstream_model": up,
                "fault_class": str(val.get("fault_class") or "SKIPPED_BY_MODALITY"),
                "recorded_at_utc": str(val.get("recorded_at_utc") or ""),
                "reason": str(val.get("reason") or ""),
            }
    return cleaned


def active_runtime_exclusion_keys(state: Mapping[str, Any]) -> set[tuple[str, str]]:
    """Return ``(provider_lower, upstream_lower)`` pairs persistently excluded from chat sweeps."""
    raw = state.get("runtime_exclusions")
    if not isinstance(raw, Mapping):
        return set()
    excluded: set[tuple[str, str]] = set()
    for key, entry in raw.items():
        if not isinstance(entry, Mapping):
            continue
        prov = str(entry.get("provider") or "").strip().lower()
        up = str(entry.get("upstream_model") or "").strip().lower()
        if prov and up:
            excluded.add((prov, up))
        elif "|" in str(key):
            p_part, u_part = str(key).split("|", 1)
            if p_part.strip() and u_part.strip():
                excluded.add((p_part.strip().lower(), u_part.strip().lower()))
    return excluded


def record_runtime_exclusion(  # noqa: PLR0913
    state: dict[str, Any],
    *,
    provider: str,
    upstream_model: str,
    reason: str = "",
    fault_class: str = "SKIPPED_BY_MODALITY",
    now: float | None = None,
) -> bool:
    """Persist a runtime chat-sweep exclusion for access-gated or non-chat modality models."""
    clean_prov, clean_up = provider.strip(), upstream_model.strip()
    if not clean_prov or not clean_up:
        return False
    moment = time.time() if now is None else float(now)
    bucket = state.setdefault("runtime_exclusions", {})
    if not isinstance(bucket, dict):
        bucket = {}
        state["runtime_exclusions"] = bucket
    bucket[exclusion_key(clean_prov, clean_up)] = {
        "provider": clean_prov,
        "upstream_model": clean_up,
        "fault_class": fault_class.strip() or "SKIPPED_BY_MODALITY",
        "recorded_at_utc": datetime.fromtimestamp(moment, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reason": reason.strip()[:240],
    }
    return True


def _model_provider_maps(models_catalog: Any) -> tuple[dict[str, str], dict[str, str]]:
    raw_models = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (list(models_catalog) if isinstance(models_catalog, Sequence) else [])
    )
    prov_by_slot: dict[str, str] = {}
    up_by_slot: dict[str, str] = {}
    for entry in raw_models:
        if isinstance(entry, Mapping) and (mid := str(entry.get("model_id") or "").strip()):
            prov_by_slot[mid] = str(entry.get("provider") or "").strip()
            up_by_slot[mid] = str(entry.get("upstream_model") or "").strip()
    return prov_by_slot, up_by_slot


def _sync_single_run_cooldown(
    run: Mapping[str, Any],
    state: dict[str, Any],
    prov_by_slot: Mapping[str, str],
    up_by_slot: Mapping[str, str],
    now: float | None,
) -> tuple[bool, dict[str, str] | None]:
    from adapters.eval_parts.explore_state import (  # noqa: PLC0415
        clear_degraded_cooldown,
        record_degraded_cooldown,
        revoke_retired_clearance,
    )

    if run.get("fault_owner") == "checker" or run.get("checker_infra"):
        return False, None
    base_slot = str(run.get("base_slot_id") or run.get("slot_id") or "").strip()
    prov = prov_by_slot.get(base_slot, "")
    up = str(
        run.get("upstream_model_override")
        or run.get("upstream_model")
        or up_by_slot.get(base_slot, "")
    ).strip()
    if not prov or not up:
        return False, None
    fc = str(run.get("fault_class") or "").strip().upper()
    reason_slug = str(run.get("failure_reason") or "").strip()
    err_text = str(run.get("last_error_reason") or reason_slug or "")
    is_modality_err = (
        fc == "SKIPPED_BY_MODALITY"
        or reason_slug == "skipped_by_modality"
        or is_non_chat_endpoint_error(err_text)
    )
    if is_modality_err or fc == "UPSTREAM_ACCESS_GATE" or reason_slug == "access_gated":
        eff_fc = "SKIPPED_BY_MODALITY" if is_modality_err else "UPSTREAM_ACCESS_GATE"
        ok = record_runtime_exclusion(
            state, provider=prov, upstream_model=up, reason=err_text, fault_class=eff_fc, now=now
        )
        return (
            (True, {"provider": prov, "upstream_model": up, "fault_class": eff_fc})
            if ok
            else (False, None)
        )
    is_missing_404 = (
        bool(run.get("dead_model"))
        or reason_slug in {"http_404", "http_404_not_found"}
        or run.get("last_http_status") == _HTTP_NOT_FOUND
    ) and fc not in INTERNAL_FAULT_CLASSES
    if fc in {"UPSTREAM_PROVIDER_FAULT", "UPSTREAM_MODEL_DEPRECATED"} or is_missing_404:
        eff_fc = fc or "UPSTREAM_MODEL_DEPRECATED"
        revoked = revoke_retired_clearance(state, provider=prov, upstream_model=up)
        recorded = record_degraded_cooldown(
            state, provider=prov, upstream_model=up, reason=err_text, fault_class=eff_fc, now=now
        )
        if recorded or revoked:
            return True, {"provider": prov, "upstream_model": up, "fault_class": eff_fc}
    elif str(run.get("status") or "") == "ok" and clear_degraded_cooldown(
        state, provider=prov, upstream_model=up
    ):
        return True, None
    return False, None


def sync_degraded_cooldowns_from_runs(
    runs: Sequence[Mapping[str, Any]],
    *,
    models_catalog: Any,
    explore_state_path: Path | str | None = None,
    workspace_root: Path | None = None,
    now: float | None = None,
) -> list[dict[str, str]]:
    """Persist runtime exclusions and 24h degraded cooldowns, clearing recovered models."""
    from adapters.eval_parts.explore_state import (  # noqa: PLC0415
        load_explore_state,
        resolve_explore_state_path,
        save_explore_state,
    )

    path = resolve_explore_state_path(explore_state_path, workspace_root=workspace_root)
    if path is None:
        return []
    prov_by_slot, up_by_slot = _model_provider_maps(models_catalog)
    state = load_explore_state(path)
    changed = False
    recorded: list[dict[str, str]] = []
    for run in runs:
        did_change, rec = _sync_single_run_cooldown(run, state, prov_by_slot, up_by_slot, now)
        changed = changed or did_change
        if rec is not None:
            recorded.append(rec)
    if changed:
        save_explore_state(path, state)
    return recorded


def cold_warm_latency_summary(
    warm_latencies: Sequence[int], cold_latencies: Sequence[int]
) -> dict[str, Any]:
    """Build compact warm and cold P50 plus overhead fields for bucket summaries."""
    warm_p50 = round(float(statistics.median(warm_latencies)), 1) if warm_latencies else None
    cold_p50 = round(float(statistics.median(cold_latencies)), 1) if cold_latencies else None
    overhead = (
        round(max(0.0, cold_p50 - warm_p50), 1)
        if cold_p50 is not None and warm_p50 is not None
        else None
    )
    return {
        "warm_runs": len(warm_latencies),
        "warm_p50_ms": warm_p50,
        "cold_load_runs": len(cold_latencies),
        "cold_load_latency_ms": cold_p50,
        "cold_load_p50_ms": cold_p50,
        "cold_load_overhead_ms": overhead,
    }


def parse_json_mapping(raw: Any) -> Mapping[str, Any]:
    """Decode a JSON string into a mapping, returning an empty mapping on malformed input."""
    try:
        parsed = json.loads(str(raw)) if raw else None
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def write_routing_feedback_json(
    feedback: Mapping[str, Any], output_path: Path | str, *, catalogs_dir: Path | None = None
) -> str:
    """Persist a redacted routing-feedback snapshot strictly outside ``catalogs/``."""
    target = _ensure_safe_output_path(output_path, catalogs_dir=catalogs_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    redacted = dict(redact_payload_values(feedback, redact_pii=True))
    target.write_text(json.dumps(redacted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(target)


def resolve_fault_class_and_reason(
    drafter_err: Mapping[str, Any],
    fault_attr: Mapping[str, Any],
    failure_reason: str | None,
    last_error_reason: str | None,
) -> tuple[str | None, str | None]:
    """Resolve ``(fault_class, failure_reason)`` honoring non-chat modality errors."""
    if last_error_reason and is_non_chat_endpoint_error(last_error_reason):
        return "SKIPPED_BY_MODALITY", "skipped_by_modality"
    fc = str(drafter_err.get("fault_class") or fault_attr.get("fault_class") or "").strip()
    return (fc or None), failure_reason


def estimated_run_cost(
    drafter: Mapping[str, Any], metrics: Mapping[str, Any], traj: Mapping[str, Any]
) -> float:
    """Return the first non-negative ``estimated_cost_usd`` across drafter, metrics, or trace."""
    return next(
        (
            max(0.0, float(v))
            for src in (drafter, metrics, traj)
            if isinstance(v := src.get("estimated_cost_usd"), int | float)
            and not isinstance(v, bool)
        ),
        0.0,
    )


def build_variant_skip_metric(job: Mapping[str, Any], decision: Any) -> dict[str, Any]:
    """Build a neutral variant-quarantined skip metric with ``reward_signal=None``."""
    raw_case = job.get("case")
    case: Mapping[str, Any] = raw_case if isinstance(raw_case, Mapping) else {}
    zeros = dict.fromkeys(("latency_ms", "input_tokens", "output_tokens", "thinking_tokens"), 0)
    falses = dict.fromkeys(
        (
            "verdict_valid",
            "rate_limited",
            "billing_required",
            "dead_model",
            "transient_error",
            "checker_infra",
        ),
        False,
    )
    return {
        "pass_index": int(job.get("pass_index") or 1),
        "tested_role": str(job.get("tested_role") or "drafter"),
        "slot_id": str(job.get("display_slot_id") or job.get("slot_id") or ""),
        "base_slot_id": str(job.get("slot_id") or ""),
        "upstream_model": job.get("upstream_model_override"),
        "upstream_model_override": job.get("upstream_model_override"),
        "checker_slot_id": str(job.get("checker_slot_id") or ""),
        "case_id": str(case.get("case_id") or ""),
        "role_id": case.get("role_id"),
        "skill_id": case.get("skill_id"),
        "status": "blocked",
        "agreement_status": "blocked",
        "fault_owner": "drafter",
        "fault_scope": "variant",
        **zeros,
        **falses,
        "infra_fault": True,
        "skipped_variant_quarantined": True,
        "failure_reason": "skipped_variant_quarantined",
        "fault_class": "SKIPPED_VARIANT_QUARANTINED",
        "fault_attribution": None,
        "last_http_status": None,
        "last_error_reason": (
            f"Skipped quarantined variant ({decision.cooling_key}); sibling models stay eligible."
        ),
        "quota_source": decision.quota_source,
        "estimated_cost_usd": 0.0,
        "reward_signal": None,
        "is_exploration_variant": bool(job.get("is_exploration_variant", False)),
    }


__all__ = [
    "active_runtime_exclusion_keys",
    "build_variant_skip_metric",
    "cold_warm_latency_summary",
    "estimated_run_cost",
    "exclusion_key",
    "parse_json_mapping",
    "parse_runtime_exclusions",
    "record_runtime_exclusion",
    "resolve_fault_class_and_reason",
    "sync_degraded_cooldowns_from_runs",
    "write_routing_feedback_json",
]
