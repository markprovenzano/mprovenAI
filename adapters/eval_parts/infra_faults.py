"""Infra fault classification, 429 metadata extraction, and non-blocking cooldown guards."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.model_check_parts.gate_loop import _resolve_loop_harness_profile
from adapters.model_check_parts.telemetry_log import (
    append_trajectory_jsonl,
    validate_and_redact_trajectory,
)
from adapters.quota import DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS, peek_slot_cooldown
from mprovenAI.harness.runtime_policy import build_trajectory_record

INFRA_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "rate_limit_exceeded",
        "skipped_pool_cooling",
        "billing_required",
        "access_gated",
        "provider_timeout",
        "endpoint_unreachable",
        "model_unavailable",
        "internal_param_error",
        "internal_routing_error",
        "internal_adapter_error",
    }
)
INFRA_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "UPSTREAM_ACCESS_GATE",
        "UPSTREAM_PROVIDER_FAULT",
        "UPSTREAM_MODEL_DEPRECATED",
        "SKIPPED_POOL_COOLING",
        "SKIPPED_BUDGET_CAP",
        "INTERNAL_PARAM",
        "INTERNAL_ROUTING",
        "INTERNAL_ADAPTER",
    }
)
_INFRA_BOOL_FLAGS: tuple[str, ...] = (
    "infra_fault",
    "rate_limited",
    "billing_required",
    "dead_model",
    "transient_error",
    "job_timed_out",
    "skipped_pool_cooling",
)
BUDGET_EXEMPT_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "rate_limit_exceeded",
        "skipped_pool_cooling",
        "access_gated",
        "provider_timeout",
        "endpoint_unreachable",
        "billing_required",
    }
)
BUDGET_EXEMPT_FAULT_CLASSES: frozenset[str] = frozenset(
    {"UPSTREAM_ACCESS_GATE", "UPSTREAM_PROVIDER_FAULT", "SKIPPED_POOL_COOLING"}
)
_HTTP_CLIENT_ERROR_MIN = 400


def is_infra_fault_metric(run: Mapping[str, Any]) -> bool:
    """Return True when ``run`` reflects an infra, transport, quota, or access-gate fault."""
    if run.get("fault_owner") == "checker" or bool(run.get("checker_infra")):
        return False
    if any(bool(run.get(flag)) for flag in _INFRA_BOOL_FLAGS):
        return True
    fc = str(run.get("fault_class") or "").strip().upper()
    if fc in INFRA_FAULT_CLASSES:
        return True
    reason = str(run.get("failure_reason") or "").strip()
    if reason in INFRA_FAILURE_REASONS or reason.startswith("http_"):
        return True
    code = run.get("last_http_status")
    return isinstance(code, int) and not isinstance(code, bool) and code >= _HTTP_CLIENT_ERROR_MIN


def is_budget_exempt_infra_fault(metric: Mapping[str, Any]) -> bool:
    """Return True for infra/rate-limit/cooldown faults exempt from consecutive failure halts."""
    if is_infra_fault_metric(metric):
        return True
    reason = str(metric.get("failure_reason") or "").strip()
    if reason in BUDGET_EXEMPT_FAILURE_REASONS:
        return True
    fc = str(metric.get("fault_class") or "").strip().upper()
    return fc in BUDGET_EXEMPT_FAULT_CLASSES


def _optional_nonneg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _hot_quota_source(gov: Any) -> str | None:
    if not isinstance(gov, Mapping):
        return None
    for key in ("buckets", "pools"):
        rows = gov.get(key)
        if not isinstance(rows, Sequence) or isinstance(rows, str | bytes):
            continue
        for item in rows:
            if not isinstance(item, Mapping):
                continue
            cool = item.get("cooldown_seconds")
            if isinstance(cool, int | float) and not isinstance(cool, bool) and float(cool) > 0:
                src = str(item.get("quota_source") or "").strip()
                if src:
                    return src
    return None


def extract_rate_limit_metadata(part: Any) -> tuple[int | None, str | None]:
    """Extract ``(retry_after_seconds, quota_source)`` from a role error or quota payload."""
    if not isinstance(part, Mapping):
        return None, None
    raw_err = part.get("error")
    err: Mapping[str, Any] = raw_err if isinstance(raw_err, Mapping) else {}
    raw_obs = part.get("quota_observation")
    obs: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    retry_after = _optional_nonneg_int(err.get("retry_after_seconds"))
    if retry_after is None:
        retry_after = _optional_nonneg_int(obs.get("retry_after_seconds"))
    quota_source = str(err.get("quota_source") or obs.get("quota_source") or "").strip() or None
    if quota_source is None:
        quota_source = _hot_quota_source(part.get("quota_governor"))
    return retry_after, quota_source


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


def build_timeout_metric(job: Mapping[str, Any], elapsed_ms: int) -> dict[str, Any]:
    """Build a structured single-job timeout metric isolating the slow call from sibling slots."""
    return {
        **_base_infra_metric(job),
        "latency_ms": max(1, int(elapsed_ms)),
        "job_timed_out": True,
        "failure_reason": "provider_timeout",
        "last_error_reason": f"Per-job latency timeout exceeded ({elapsed_ms}ms).",
        "reward_signal": -1.0,
    }


def build_skipped_cooling_metric(
    job: Mapping[str, Any], remaining_seconds: float, cooling_key: str
) -> dict[str, Any]:
    """Build a clean ``skipped_pool_cooling`` metric without sleeping or issuing an HTTP call."""
    rounded = round(max(0.0, float(remaining_seconds)), 3)
    return {
        **_base_infra_metric(job),
        "skipped_pool_cooling": True,
        "cooldown_remaining_seconds": rounded,
        "cooling_pool_key": cooling_key,
        "failure_reason": "skipped_pool_cooling",
        "fault_class": "SKIPPED_POOL_COOLING",
        "last_error_reason": (
            f"Skipped outbound call while pool/bucket cools ({rounded:.1f}s remaining)."
        ),
        "reward_signal": None,
    }


def check_job_pool_cooldown(
    active: Mapping[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return a ``skipped_pool_cooling`` metric when open cooldown exceeds the sweep threshold."""
    raw_threshold = ctx.get("cooldown_skip_threshold_seconds", DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS)
    if (
        raw_threshold is None
        or isinstance(raw_threshold, bool)
        or not isinstance(raw_threshold, int | float)
        or float(raw_threshold) <= 0
    ):
        return None
    if slot_id in (ctx.get("local_slot_set") or set()):
        return None
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    if slot_entry is None:
        return None
    secret_override = (
        str(d_ovr.get("secret_ref") or "").strip() or None if isinstance(d_ovr, Mapping) else None
    )
    endpoint_override = (
        str(d_ovr.get("endpoint_url") or "").strip() or None if isinstance(d_ovr, Mapping) else None
    )
    remaining_s, cooling_key = peek_slot_cooldown(
        slot_entry,
        governor=ctx.get("quota_governor"),
        secret_ref_override=secret_override,
        endpoint_url_override=endpoint_override,
    )
    if remaining_s > float(raw_threshold):
        return build_skipped_cooling_metric(active, remaining_s, cooling_key)
    return None


def is_drafter_infra_fault(metric: Mapping[str, Any], report: Mapping[str, Any]) -> bool:
    """Return True when the drafter failed due to transport, quota, or infra fault."""
    if is_infra_fault_metric(metric):
        return True
    drafter = report.get("drafter")
    return (
        isinstance(drafter, Mapping)
        and drafter.get("status") == "error"
        and not bool(metric.get("checker_infra"))
    )


def format_rate_limit_reason(
    redacted_detail: str, retry_after: int | None, quota_source: str | None
) -> str:
    """Format an HTTP 429 diagnostic string with redacted detail, retry-after, and quota source."""
    meta: list[str] = []
    if retry_after is not None and "retry_after=" not in redacted_detail:
        meta.append(f"retry_after={retry_after}s")
    if quota_source and "quota_source=" not in redacted_detail:
        meta.append(f"quota_source={quota_source}")
    if redacted_detail and meta:
        return f"HTTP 429: {redacted_detail} ({', '.join(meta)})"
    if redacted_detail:
        return f"HTTP 429: {redacted_detail}"
    if meta:
        return f"HTTP 429 (rate_limit_exceeded; {', '.join(meta)})"
    return "HTTP 429 (rate_limit_exceeded)"


def append_sweep_halt_trace(
    tracker: CycleBudgetTracker, ctx: Mapping[str, Any], log_lock: threading.Lock
) -> None:
    """Emit a redacted budget-halt trajectory trace when a sweep cycle halts cleanly."""
    log_path = ctx.get("trajectory_log_path")
    if log_path is None or not tracker.halted:
        return
    shared_kw = ctx.get("shared_loop_kwargs") or {}
    profile = _resolve_loop_harness_profile(str(shared_kw.get("harness_id") or "dev"))
    halt = tracker.to_trajectory_budget_halt()
    reason = str(tracker.halt_reason or "budget_cap_reached")
    record = build_trajectory_record(
        profile=profile,
        step_name="eval_sweep_budget_halt",
        phase_before="EVAL_SWEEP",
        phase_after=None,
        status="blocked",
        reward_signal=-0.5,
        stages_executed=["budget_guardrail_halt", "emit_telemetry"],
        failure_ids=list(dict.fromkeys(["budget_cap_reached", reason])),
        latency_ms=int(halt.get("elapsed_ms") or 0),
        estimated_cost_usd=float(halt.get("estimated_cost_usd") or 0.0),
        input_tokens=int(halt.get("total_tokens_used") or 0),
        output_tokens=0,
        attempt_count=max(1, int(halt.get("iterations_used") or 1)),
        redact_pii=True,
    )
    record["budget_halt"] = halt
    validated = validate_and_redact_trajectory(record)
    with log_lock:
        append_trajectory_jsonl(log_path, validated, catalogs_dir=ctx.get("catalogs_dir"))


__all__ = [
    "BUDGET_EXEMPT_FAILURE_REASONS",
    "BUDGET_EXEMPT_FAULT_CLASSES",
    "INFRA_FAILURE_REASONS",
    "INFRA_FAULT_CLASSES",
    "append_sweep_halt_trace",
    "build_skipped_cooling_metric",
    "build_timeout_metric",
    "check_job_pool_cooldown",
    "extract_rate_limit_metadata",
    "find_catalog_slot_entry",
    "format_rate_limit_reason",
    "is_budget_exempt_infra_fault",
    "is_drafter_infra_fault",
    "is_infra_fault_metric",
]
