"""Structured eval-sweep infra-fault metric builders and cooldown-skip guards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.quota import DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS, peek_slot_cooldown_detail


def find_catalog_slot_entry(models_catalog: Any, slot_id: str) -> Mapping[str, Any] | None:
    """Locate one model catalog dictionary matching ``slot_id``."""
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (models_catalog if isinstance(models_catalog, Sequence) else ())
    )
    if isinstance(raw, str | bytes):
        return None
    for entry in raw:
        if isinstance(entry, Mapping) and str(entry.get("model_id") or "").strip() == slot_id:
            return entry
    return None


def _base_infra_metric(job: Mapping[str, Any]) -> dict[str, Any]:
    raw_case = job.get("case")
    case: Mapping[str, Any] = raw_case if isinstance(raw_case, Mapping) else {}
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
        "verdict_valid": False,
        "fault_owner": "drafter",
        "latency_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "rate_limited": False,
        "billing_required": False,
        "dead_model": False,
        "transient_error": True,
        "checker_infra": False,
        "infra_fault": True,
        "fault_class": None,
        "fault_attribution": None,
        "last_http_status": None,
        "estimated_cost_usd": 0.0,
        "is_exploration_variant": bool(job.get("is_exploration_variant", False)),
    }


def build_checker_unavailable_metric(job: Mapping[str, Any]) -> dict[str, Any]:
    """Build a neutral checker-pairing skip metric without penalizing drafter health."""
    return {
        **_base_infra_metric(job),
        "fault_owner": "checker",
        "fault_role": "checker",
        "checker_infra": True,
        "infra_fault": False,
        "transient_error": False,
        "checker_failure_ids": ["checker_unavailable"],
        "failure_reason": "checker_unavailable",
        "last_error_reason": "No distinct-lineage ready checker slot available.",
        "reward_signal": None,
    }


def build_timeout_metric(job: Mapping[str, Any], elapsed_ms: int) -> dict[str, Any]:
    """Build a structured single-job timeout metric isolating the slow call from sibling slots."""
    return {
        **_base_infra_metric(job),
        "latency_ms": max(1, int(elapsed_ms)),
        "job_timed_out": True,
        "failure_reason": "request_timeout",
        "last_error_reason": f"Per-job latency timeout exceeded ({elapsed_ms}ms).",
        "reward_signal": None,
    }


def build_skipped_cooling_metric(
    job: Mapping[str, Any],
    remaining_seconds: float,
    cooling_key: str,
    *,
    cooldown_scope: str = "pool",
) -> dict[str, Any]:
    """Build a pool or slot-timeout cooldown skip metric without issuing an HTTP call."""
    rounded, is_slot = (
        round(max(0.0, float(remaining_seconds)), 3),
        cooldown_scope == "slot_timeout",
    )
    msg = (
        f"Skipped outbound call while slot timeout cooldown clears ({rounded:.1f}s remaining)."
        if is_slot
        else f"Skipped outbound call while pool/bucket cools ({rounded:.1f}s remaining)."
    )
    return {
        **_base_infra_metric(job),
        "skipped_pool_cooling": not is_slot,
        "skipped_slot_timeout_cooling": is_slot,
        "cooldown_remaining_seconds": rounded,
        "cooling_slot_key" if is_slot else "cooling_pool_key": cooling_key,
        "failure_reason": "skipped_slot_timeout_cooling" if is_slot else "skipped_pool_cooling",
        "fault_class": "SKIPPED_SLOT_TIMEOUT_COOLING" if is_slot else "SKIPPED_POOL_COOLING",
        "last_error_reason": msg,
        "reward_signal": None,
    }


def check_job_pool_cooldown(
    active: Mapping[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return a pool or slot-timeout cooldown skip metric when an active cooldown is open."""
    if "cooldown_skip_threshold_seconds" in ctx:
        raw_t = ctx.get("cooldown_skip_threshold_seconds")
        if (
            raw_t is None
            or isinstance(raw_t, bool)
            or not isinstance(raw_t, int | float)
            or float(raw_t) < 0
        ):
            return None
        threshold = float(raw_t)
    else:
        threshold = 0.0 if DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS >= 0 else 0.0
    if slot_id in (ctx.get("local_slot_set") or set()):
        return None
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    if slot_entry is None:
        return None
    sec_ovr = (
        str(d_ovr.get("secret_ref") or "").strip() or None if isinstance(d_ovr, Mapping) else None
    )
    ep_ovr = (
        str(d_ovr.get("endpoint_url") or "").strip() or None if isinstance(d_ovr, Mapping) else None
    )
    up_ovr = (
        str(active.get("upstream_model_override") or "").strip()
        or (str(d_ovr.get("upstream_model") or "").strip() if isinstance(d_ovr, Mapping) else "")
        or None
    )
    rem, ckey, scope = peek_slot_cooldown_detail(
        slot_entry,
        governor=ctx.get("quota_governor"),
        secret_ref_override=sec_ovr,
        endpoint_url_override=ep_ovr,
        upstream_model_override=up_ovr,
    )
    if rem > threshold:
        return build_skipped_cooling_metric(active, rem, ckey, cooldown_scope=scope or "pool")
    return None


__all__ = [
    "build_checker_unavailable_metric",
    "build_skipped_cooling_metric",
    "build_timeout_metric",
    "check_job_pool_cooldown",
    "find_catalog_slot_entry",
]
