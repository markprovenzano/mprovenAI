"""Dynamic latency-scaled timeout backoff helpers for slow-lane cloud slots."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from adapters.quota import shared_governor
from adapters.quota_parts.admission_policy import load_admission_policy
from adapters.quota_parts.buckets import derive_bucket_key, is_loopback_endpoint
from adapters.quota_parts.rolling_window import compute_dynamic_timeout_backoff_seconds
from adapters.quota_parts.slot_faults import slot_fault_key

from .infra_faults import find_catalog_slot_entry
from .job_budget_health import (
    collect_observed_slot_latencies,
    lookup_observed_slot_latency_ms,
    timeout_cooldown_key,
)
from .runtime_policy import EvalRuntimePolicy, load_eval_runtime_policy


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _runtime_policy_from_ctx(ctx: Mapping[str, Any]) -> EvalRuntimePolicy:
    raw_pol = ctx.get("eval_runtime_policy")
    return raw_pol if isinstance(raw_pol, EvalRuntimePolicy) else load_eval_runtime_policy()


def _timeout_cooldown_target(
    slot_id: str, d_ovr: Mapping[str, Any] | None, ctx: Mapping[str, Any]
) -> tuple[Mapping[str, Any], str, str | None] | None:
    if slot_id in (ctx.get("local_slot_set") or set()):
        return None
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    if slot_entry is None:
        return None
    ovr_ep = d_ovr.get("endpoint_url") if isinstance(d_ovr, Mapping) else None
    endpoint_url = _opt_str(ovr_ep) or _opt_str(slot_entry.get("endpoint_url"))
    if not endpoint_url or is_loopback_endpoint(endpoint_url):
        return None
    ovr_sec = d_ovr.get("secret_ref") if isinstance(d_ovr, Mapping) else None
    secret_ref = _opt_str(ovr_sec) or _opt_str(slot_entry.get("secret_ref"))
    return slot_entry, endpoint_url, secret_ref


def _resolve_timeout_backoff_seconds(  # noqa: PLR0913
    slot_id: str,
    fault_slot_id: str,
    ovr_up: str | None,
    ctx: Mapping[str, Any],
    *,
    ctrl: Any,
    timeout_streak: int | None,
    observed_latency_ms: float | None,
    legacy_ceiling_seconds: float,
) -> float:
    rolling = getattr(ctrl, "rolling", None)
    adm_pol = getattr(ctrl, "policy", None) or load_admission_policy()
    if rolling is not None:
        was_reduced = (
            rolling.timeout_streak(fault_slot_id) >= 1
            or rolling.timeout_rate(fault_slot_id) >= adm_pol.timeout_rate_degrade_threshold
        )
        if timeout_streak is None:
            rolling.record(
                slot_id, latency_ms=0, timed_out=True, failed=True, fault_key=fault_slot_id
            )
            return float(
                rolling.timeout_backoff_seconds(
                    fault_slot_id,
                    slot_id=slot_id,
                    concurrency_reduced=was_reduced,
                    policy=adm_pol,
                )
            )
        p50 = observed_latency_ms or rolling.p50_latency_ms(fault_slot_id)
        return compute_dynamic_timeout_backoff_seconds(
            timeout_streak=timeout_streak,
            observed_p50_ms=p50,
            timeout_rate=rolling.timeout_rate(fault_slot_id),
            concurrency_reduced=was_reduced,
            policy=adm_pol,
        )
    if timeout_streak is None:
        streaks = ctx.setdefault("_timeout_streaks", {}) if isinstance(ctx, dict) else {}
        streak = int(streaks.get(fault_slot_id, 0)) + 1
        if isinstance(ctx, dict):
            streaks[fault_slot_id] = streak
    else:
        streak = int(timeout_streak)
    obs_ms = observed_latency_ms or lookup_observed_slot_latency_ms(
        slot_id, observed_latencies=collect_observed_slot_latencies(ctx), upstream_model=ovr_up
    )
    backoff = compute_dynamic_timeout_backoff_seconds(
        timeout_streak=streak, observed_p50_ms=obs_ms, policy=adm_pol
    )
    if backoff > 0.0 and obs_ms is None:
        return round(min(backoff, max(1.0, legacy_ceiling_seconds)), 3)
    return backoff


def record_slot_timeout_cooldown(  # noqa: PLR0913
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
    *,
    admission: Any = None,
    timeout_streak: int | None = None,
    observed_latency_ms: float | None = None,
) -> float:
    """Record latency-scaled timeout backoff on repeated timeouts; return 0.0 on streak 1."""
    target = _timeout_cooldown_target(slot_id, d_ovr, ctx)
    if target is None:
        return 0.0
    slot_entry, endpoint_url, secret_ref = target
    governor = ctx.get("quota_governor")
    active_gov = governor if governor is not None else shared_governor()
    if active_gov is None or active_gov.policy is None:
        return 0.0
    bucket_key = derive_bucket_key(
        provider=str(slot_entry.get("provider") or "").strip(),
        endpoint_url=endpoint_url,
        secret_ref=secret_ref,
        quota_bucket_key=_opt_str(slot_entry.get("quota_bucket_key")),
    )
    ovr_up = _opt_str(d_ovr.get("upstream_model")) if isinstance(d_ovr, Mapping) else None
    fault_slot_id = timeout_cooldown_key(
        slot_id, ovr_up, base_upstream_model=_opt_str(slot_entry.get("upstream_model"))
    )
    ctrl = admission if admission is not None else ctx.get("admission_controller")
    pol = _runtime_policy_from_ctx(ctx)
    backoff_s = _resolve_timeout_backoff_seconds(
        slot_id,
        fault_slot_id,
        ovr_up,
        ctx,
        ctrl=ctrl,
        timeout_streak=timeout_streak,
        observed_latency_ms=observed_latency_ms,
        legacy_ceiling_seconds=pol.slot_timeout_cooldown_seconds,
    )
    if backoff_s <= 0.0:
        return 0.0
    obs = {
        "quota_source": "catalog_fallback",
        "pressure": True,
        "pressure_scope": "slot",
        "retry_after_seconds": backoff_s,
    }
    active_gov.record_slot_fault(
        bucket_key,
        fault_slot_id,
        obs,
        rpm_limit=slot_entry.get("rpm_limit"),
        tpm_limit=slot_entry.get("tpm_limit"),
    )
    if ctrl is not None and hasattr(ctrl, "mark_reprobe_pending"):
        ctrl.mark_reprobe_pending(slot_fault_key(bucket_key, fault_slot_id))
    return backoff_s


def effective_admitted_timeout(
    timeout_s: float | None,
    decision: Any,
    tracker: Any,
    ctx: Mapping[str, Any],
) -> float | None:
    """Apply admission timeout recommendation clamped to remaining wall-clock and explicit cap."""
    raw_explicit = ctx.get("job_timeout_seconds")
    if (
        isinstance(raw_explicit, int | float)
        and not isinstance(raw_explicit, bool)
        and float(raw_explicit) > 0
    ):
        return timeout_s
    if decision is None or decision.recommended_timeout_seconds is None:
        return timeout_s
    rem_s = tracker.remaining_wall_clock_seconds() if tracker is not None else None
    rec_t = float(decision.recommended_timeout_seconds)
    return min(rec_t, rem_s) if rem_s is not None else rec_t


def _parse_deadline_utc(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    if isinstance(raw, str) and (txt := raw.strip()):
        try:
            dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return None


def remaining_deadline_seconds(ctx: Mapping[str, Any]) -> float | None:
    """Return seconds remaining until cooperative ``deadline_utc`` in ``ctx``, or None."""
    if (deadline := _parse_deadline_utc(ctx.get("deadline_utc"))) is None:
        return None
    now_fn = ctx.get("clock")
    now_dt = now_fn() if callable(now_fn) else datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    return (deadline - now_dt).total_seconds()


def cooperative_stop_reached(ctx: Mapping[str, Any]) -> bool:
    """Return True when cooperative ``stop_event`` is set or ``deadline_utc`` has elapsed."""
    ev = ctx.get("stop_event")
    if isinstance(ev, threading.Event) and ev.is_set():
        return True
    rem = remaining_deadline_seconds(ctx)
    return rem is not None and rem <= 0.0


def invoke_sweep_doctor(
    loaded_models: Any,
    explicit_union: Sequence[str],
    *,
    doctor_runner: Any,
    **doctor_kw: Any,
) -> tuple[set[str], dict[str, Any]]:
    """Run doctor discovery with explicit paused-slot unpausing."""
    from .variants import paused_slot_ids, unpause_explicit_for_probe  # noqa: PLC0415

    paused_ids = paused_slot_ids(loaded_models)
    probe_models = (
        unpause_explicit_for_probe(loaded_models, set(explicit_union))
        if explicit_union
        else loaded_models
    )
    return paused_ids, dict(doctor_runner(probe_models, **doctor_kw))


__all__ = [
    "cooperative_stop_reached",
    "effective_admitted_timeout",
    "invoke_sweep_doctor",
    "record_slot_timeout_cooldown",
    "remaining_deadline_seconds",
]
