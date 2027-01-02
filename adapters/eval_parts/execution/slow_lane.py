"""Slow-lane cloud isolation, latency-scaled timeout backoff, and cooperative stop guards."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.eval_parts.execution.runtime_policy import (
    EvalRuntimePolicy,
    load_eval_runtime_policy,
)
from adapters.eval_parts.faults.infra_faults import find_catalog_slot_entry
from adapters.eval_parts.scheduling.variants import paused_slot_ids, unpause_explicit_for_probe
from adapters.quota import shared_governor
from adapters.quota_parts.admission_policy import load_admission_policy
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key, is_loopback_endpoint
from adapters.quota_parts.rolling_window import compute_dynamic_timeout_backoff_seconds
from adapters.quota_parts.slot_faults import slot_fault_key


def timeout_cooldown_key(
    slot_id: str,
    upstream_model: str | None = None,
    *,
    base_upstream_model: str | None = None,
) -> str:
    """Return a variant-scoped timeout cooldown key isolating variants from base slots."""
    clean_slot = slot_id.strip()
    if not clean_slot:
        return ""
    clean_up = (upstream_model or "").strip()
    clean_base = (base_upstream_model or "").strip()
    if clean_up and clean_up != clean_base:
        return f"{clean_slot}@{clean_up}"
    return clean_slot


_LATENCY_KEYS: tuple[str, ...] = (
    "p95_latency_ms",
    "median_latency_ms",
    "warm_p50_ms",
    "p50_latency_ms",
    "latency_ms",
)


def _positive_ms(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and float(value) > 0.0:
        return float(value)
    return None


def _row_latency_ms(row: Any) -> float | None:
    if (direct := _positive_ms(row)) is not None:
        return direct
    if not isinstance(row, Mapping):
        return None
    for key in _LATENCY_KEYS:
        if (val := _positive_ms(row.get(key))) is not None:
            return val
    return None


def _record_max_latency(store: dict[Any, float], key: Any, value: float | None) -> None:
    if value is not None and value > store.get(key, 0.0):
        store[key] = value


_PAIR_KEY_LEN = 2


def _ingest_latency_mapping(store: dict[Any, float], raw: Any) -> None:
    if not isinstance(raw, Mapping):
        return
    for key, val in raw.items():
        if isinstance(key, tuple) and len(key) == _PAIR_KEY_LEN:
            sid, up = str(key[0] or "").strip(), str(key[1] or "").strip().lower()
            if sid and up:
                _record_max_latency(store, (sid, up), _row_latency_ms(val))
            continue
        sid = str(key or "").strip()
        if not sid:
            continue
        _record_max_latency(store, sid, _row_latency_ms(val))
        if isinstance(val, Mapping) and isinstance(val.get("by_upstream"), Mapping):
            for up_k, up_v in val["by_upstream"].items():
                if clean_up := str(up_k or "").strip().lower():
                    _record_max_latency(store, (sid, clean_up), _row_latency_ms(up_v))


def collect_observed_slot_latencies(ctx: Mapping[str, Any] | None) -> dict[Any, float]:
    """Collect empirical steady-state slot latencies from ctx feedback and warehouse signals."""
    if not isinstance(ctx, Mapping):
        return {}
    out: dict[Any, float] = {}
    _ingest_latency_mapping(out, ctx.get("observed_slot_latency_ms"))
    fb = ctx.get("routing_feedback")
    if isinstance(fb, Mapping):
        _ingest_latency_mapping(out, fb.get("slot_outcomes"))
        _ingest_latency_mapping(out, fb.get("by_slot"))
    _ingest_latency_mapping(out, ctx.get("warehouse_signals"))
    return out


def _rolling_observed_ms(admission: Any, clean: str, upstream_model: str | None) -> float | None:
    rolling = getattr(admission, "rolling", None)
    if rolling is None or not callable(getattr(rolling, "p95_latency_ms", None)):
        return None
    roll_keys = [clean]
    if upstream_model and upstream_model.strip():
        roll_keys.insert(0, f"{clean}@{upstream_model.strip()}")
    vals = [
        val for rkey in roll_keys if (val := _positive_ms(rolling.p95_latency_ms(rkey))) is not None
    ]
    return max(vals) if vals else None


def lookup_observed_slot_latency_ms(
    slot_id: str | None,
    *,
    observed_latencies: Mapping[Any, float] | None = None,
    admission: Any = None,
    upstream_model: str | None = None,
) -> float | None:
    """Resolve the highest observed steady-state latency across rolling P95 and history."""
    clean = (slot_id or "").strip()
    if not clean:
        return None
    best = _rolling_observed_ms(admission, clean, upstream_model)
    if not isinstance(observed_latencies, Mapping):
        return best
    up_l = (upstream_model or "").strip().lower()
    keys: list[Any] = [clean]
    if up_l:
        keys = [
            (clean, up_l),
            f"{clean}[{upstream_model.strip()}]" if upstream_model else "",
            clean,
        ]
    for key in keys:
        if key and (val := _positive_ms(observed_latencies.get(key))) is not None:
            best = val if best is None else max(best, val)
    return best


def slow_lane_timeout_headroom(
    base: float | None,
    *,
    slow_lane_timeout_seconds: float,
    max_latency_ms: int | None,
) -> float:
    """Grant bounded slow-lane timeout headroom capped by cycle max_latency_ms."""
    lat_cap = (
        float(max_latency_ms) / 1000.0
        if isinstance(max_latency_ms, int | float)
        and not isinstance(max_latency_ms, bool)
        and float(max_latency_ms) > 0.0
        else None
    )
    slow_t = (
        min(slow_lane_timeout_seconds, lat_cap)
        if lat_cap is not None
        else slow_lane_timeout_seconds
    )
    return max(base or 0.0, slow_t)


def resolve_slow_lane_timeout(  # noqa: PLR0913
    base: float | None,
    *,
    ctx: Mapping[str, Any],
    tracker: CycleBudgetTracker | None,
    slot_id: str | None,
    entry: Mapping[str, Any] | None,
    pol: Any,
    role_overrides: Mapping[str, Any] | None,
    is_slow_fn: Any,
) -> float | None:
    """Grant bounded slow-lane timeout headroom when catalog or observed latency qualifies."""
    raw_job = ctx.get("job_timeout_seconds")
    if (
        isinstance(raw_job, int | float) and not isinstance(raw_job, bool) and float(raw_job) > 0
    ) or not slot_id:
        return base
    raw_up = role_overrides.get("upstream_model") if isinstance(role_overrides, Mapping) else None
    up_ovr = raw_up.strip() if isinstance(raw_up, str) and raw_up.strip() else None
    admission = ctx.get("admission_controller")
    obs_ms = lookup_observed_slot_latency_ms(
        slot_id,
        observed_latencies=collect_observed_slot_latencies(ctx),
        admission=admission,
        upstream_model=up_ovr,
    )
    resolved = (
        slow_lane_timeout_headroom(
            base,
            slow_lane_timeout_seconds=pol.slow_lane_timeout_seconds,
            max_latency_ms=tracker.config.max_latency_ms if tracker is not None else None,
        )
        if is_slow_fn(entry, runtime_policy=pol, observed_latency_ms=obs_ms)
        else base
    )
    rolling = getattr(admission, "rolling", None)
    if rolling is not None and callable(getattr(rolling, "adaptive_timeout_seconds", None)):
        base_up = (
            str(entry.get("upstream_model") or "").strip() if isinstance(entry, Mapping) else ""
        )
        fkey = timeout_cooldown_key(slot_id, up_ovr, base_upstream_model=base_up or None)
        adaptive_t = rolling.adaptive_timeout_seconds(
            slot_id,
            base_timeout=resolved,
            fault_key=fkey,
            policy=getattr(admission, "policy", None),
        )
        if isinstance(adaptive_t, int | float) and adaptive_t > 0:
            resolved = max(resolved or 0.0, float(adaptive_t))
    return resolved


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
    paused_ids = paused_slot_ids(loaded_models)
    probe_models = (
        unpause_explicit_for_probe(loaded_models, set(explicit_union))
        if explicit_union
        else loaded_models
    )
    return paused_ids, dict(doctor_runner(probe_models, **doctor_kw))


_DEFAULT_RUNTIME_POLICY = load_eval_runtime_policy()

SLOW_LANE_LATENCY_P95_MS = int(_DEFAULT_RUNTIME_POLICY.slow_lane_latency_p95_ms)

SLOW_LANE_TIMEOUT_SECONDS = float(_DEFAULT_RUNTIME_POLICY.slow_lane_timeout_seconds)

LOCAL_COLD_LOAD_TIMEOUT_SECONDS = float(_DEFAULT_RUNTIME_POLICY.local_cold_load_timeout_seconds)


def invoke_with_job_timeout(
    fn: Callable[[], dict[str, Any]],
    *,
    timeout_seconds: float | None,
) -> tuple[dict[str, Any] | None, bool, int]:
    """Run one job call under a daemon-thread timeout without blocking interpreter exit."""
    started = time.monotonic()
    if timeout_seconds is None or timeout_seconds <= 0:
        return fn(), False, max(0, int((time.monotonic() - started) * 1000))
    outcome: dict[str, Any] = {}

    def _runner() -> None:
        try:
            outcome["result"] = fn()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=_runner, name="mproven-eval-job-timeout", daemon=True)
    worker.start()
    worker.join(timeout=timeout_seconds)
    if worker.is_alive():
        return None, True, max(1, int(timeout_seconds * 1000))
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result"), False, max(0, int((time.monotonic() - started) * 1000))


def is_local_loopback_slot(
    slot_entry: Mapping[str, Any] | None,
    *,
    slot_id: str | None = None,
    ctx: Mapping[str, Any] | None = None,
    role_overrides: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a slot targets a local_only or loopback inference endpoint."""
    clean_id = (slot_id or "").strip()
    if isinstance(ctx, Mapping) and clean_id and clean_id in (ctx.get("local_slot_set") or set()):
        return True
    if (
        isinstance(slot_entry, Mapping)
        and str(slot_entry.get("privacy_tier") or "").strip() == "local_only"
    ):
        return True
    for raw_ep in (
        role_overrides.get("endpoint_url") if isinstance(role_overrides, Mapping) else None,
        (ctx.get("resolved_local_endpoints") or {}).get(clean_id)
        if isinstance(ctx, Mapping) and clean_id
        else None,
        slot_entry.get("endpoint_url") if isinstance(slot_entry, Mapping) else None,
    ):
        if isinstance(raw_ep, str) and raw_ep.strip() and is_loopback_endpoint(raw_ep.strip()):
            return True
    return False


def _num_ge(value: Any, floor: float) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and float(value) >= floor


def is_slow_lane_slot(
    slot_entry: Mapping[str, Any] | None,
    *,
    runtime_policy: EvalRuntimePolicy | None = None,
    observed_latency_ms: float | None = None,
) -> bool:
    """Return True when a cloud slot declares or empirically exhibits high latency/timeout."""
    if not isinstance(slot_entry, Mapping) or is_local_loopback_slot(slot_entry):
        return False
    pol = runtime_policy or load_eval_runtime_policy()
    return (
        _num_ge(observed_latency_ms, pol.slow_lane_latency_p95_ms)
        or _num_ge(slot_entry.get("latency_p95_ms"), pol.slow_lane_latency_p95_ms)
        or _num_ge(slot_entry.get("timeout_seconds"), pol.slow_lane_timeout_seconds)
    )


class SlowLaneGate:
    """Serialize high-latency cloud slots and constrained-pool discovery/variant jobs."""

    def __init__(  # noqa: PLR0913
        self,
        models_catalog: Any,
        local_slots: set[str] | None = None,
        constrained_pools: set[str] | None = None,
        *,
        observed_latencies: Mapping[Any, float] | None = None,
        admission: Any = None,
        runtime_policy: EvalRuntimePolicy | None = None,
    ) -> None:
        self._models_catalog = models_catalog
        self._local_slots = set(local_slots or ())
        self._constrained_pools = set(constrained_pools or ())
        self._observed_latencies = dict(observed_latencies or {})
        self._admission = admission
        self._runtime_policy = runtime_policy
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def _named_lock(self, key: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())

    def is_slow_slot(self, slot_id: str, *, upstream_model: str | None = None) -> bool:
        """Return True when ``slot_id`` qualifies for per-slot slow-lane or AIMD isolation."""
        clean = slot_id.strip()
        if not clean or clean in self._local_slots:
            return False
        entry = find_catalog_slot_entry(self._models_catalog, clean)
        obs_ms = lookup_observed_slot_latency_ms(
            clean,
            observed_latencies=self._observed_latencies,
            admission=self._admission,
            upstream_model=upstream_model,
        )
        if is_slow_lane_slot(
            entry, runtime_policy=self._runtime_policy, observed_latency_ms=obs_ms
        ):
            return True
        rolling = getattr(self._admission, "rolling", None)
        if rolling is None or not isinstance(entry, Mapping):
            return False
        fkey = timeout_cooldown_key(
            clean, upstream_model, base_upstream_model=_opt_str(entry.get("upstream_model"))
        )
        pol = self._runtime_policy or load_eval_runtime_policy()
        if callable(getattr(rolling, "timeout_streak", None)) and rolling.timeout_streak(fkey) >= 1:
            return True
        if callable(getattr(rolling, "adaptive_timeout_seconds", None)):
            at = rolling.adaptive_timeout_seconds(
                clean,
                base_timeout=None,
                fault_key=fkey,
                policy=getattr(self._admission, "policy", None),
            )
            return _num_ge(at, pol.slow_lane_timeout_seconds)
        return False

    def slot_lock(
        self, slot_id: str, *, upstream_model: str | None = None
    ) -> AbstractContextManager[Any]:
        """Return a per-slot lock for slow-lane cloud slots, or a no-op context otherwise."""
        clean = slot_id.strip()
        if self.is_slow_slot(clean, upstream_model=upstream_model):
            return self._named_lock(f"slot:{clean}")
        return nullcontext()

    def job_lock(self, job: Mapping[str, Any]) -> AbstractContextManager[Any]:
        """Serialize slow-lane cloud slots and constrained-pool variant/discovery jobs."""
        clean = str(job.get("slot_id") or "").strip()
        if not clean or clean in self._local_slots:
            return nullcontext()
        up_ovr = str(job.get("upstream_model_override") or "").strip() or None
        if (job.get("is_exploration_variant") or up_ovr) and self._constrained_pools:
            entry = find_catalog_slot_entry(self._models_catalog, clean)
            if isinstance(entry, Mapping):
                pkey = derive_pool_key(
                    provider=str(entry.get("provider") or "").strip(),
                    endpoint_url=_opt_str(entry.get("endpoint_url")),
                    secret_ref=_opt_str(entry.get("secret_ref")),
                    quota_pool_key=_opt_str(entry.get("quota_pool_key")),
                )
                if pkey in self._constrained_pools:
                    return self._named_lock(f"pool:{pkey}")
        return self.slot_lock(clean, upstream_model=up_ovr)


def _positive_float(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        return float(value)
    return None


def _base_timeout_seconds(
    ctx: Mapping[str, Any], tracker: CycleBudgetTracker | None, slot_id: str | None
) -> float | None:
    if (explicit := _positive_float(ctx.get("job_timeout_seconds"))) is not None:
        return explicit
    candidates: list[float] = []
    if (
        tracker is not None
        and tracker.config.max_latency_ms is not None
        and (lat_s := _positive_float(tracker.config.max_latency_ms / 1000.0)) is not None
    ):
        candidates.append(lat_s)
    entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id) if slot_id else None
    if isinstance(entry, Mapping) and (slot_t := _positive_float(entry.get("timeout_seconds"))):
        candidates.append(slot_t)
    return min(candidates) if candidates else None


def _runtime_policy_from_ctx(ctx: Mapping[str, Any]) -> EvalRuntimePolicy:
    raw_pol = ctx.get("eval_runtime_policy")
    return raw_pol if isinstance(raw_pol, EvalRuntimePolicy) else load_eval_runtime_policy()


def effective_job_timeout_seconds(
    ctx: Mapping[str, Any],
    tracker: CycleBudgetTracker | None,
    *,
    slot_id: str | None = None,
    is_cold_load: bool = False,
    role_overrides: Mapping[str, Any] | None = None,
) -> float | None:
    """Resolve per-job timeout with local cold-load and telemetry-driven slow-lane headroom."""
    remaining = tracker.remaining_wall_clock_seconds() if tracker is not None else None
    if remaining is not None and remaining <= 0.0:
        return 0.0
    pol = _runtime_policy_from_ctx(ctx)
    entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id) if slot_id else None
    if is_local_loopback_slot(entry, slot_id=slot_id, ctx=ctx, role_overrides=role_overrides):
        slot_t = (
            _positive_float(entry.get("timeout_seconds")) if isinstance(entry, Mapping) else None
        )
        return max(slot_t or 0.0, pol.local_cold_load_timeout_seconds) if is_cold_load else slot_t
    base = resolve_slow_lane_timeout(
        _base_timeout_seconds(ctx, tracker, slot_id),
        ctx=ctx,
        tracker=tracker,
        slot_id=slot_id,
        entry=entry,
        pol=pol,
        role_overrides=role_overrides,
        is_slow_fn=is_slow_lane_slot,
    )
    return base if remaining is None else (min(base, remaining) if base is not None else remaining)


def clamp_role_timeout_override(
    overrides: Mapping[str, Any] | None,
    timeout_seconds: float | None,
    *,
    allow_raise: bool = False,
) -> dict[str, Any] | None:
    """Attach a bounded integer ``timeout_seconds`` onto role overrides."""
    if timeout_seconds is None or timeout_seconds <= 0:
        return dict(overrides) if isinstance(overrides, Mapping) else None
    clamped = max(1, int(math.ceil(timeout_seconds)))
    merged = dict(overrides) if isinstance(overrides, Mapping) else {}
    existing = _positive_float(merged.get("timeout_seconds"))
    merged["timeout_seconds"] = (
        clamped
        if existing is None
        else (max(int(existing), clamped) if allow_raise else min(int(existing), clamped))
    )
    return merged


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


__all__ = [
    "LOCAL_COLD_LOAD_TIMEOUT_SECONDS",
    "SLOW_LANE_LATENCY_P95_MS",
    "SLOW_LANE_TIMEOUT_SECONDS",
    "SlowLaneGate",
    "clamp_role_timeout_override",
    "collect_observed_slot_latencies",
    "cooperative_stop_reached",
    "effective_admitted_timeout",
    "effective_job_timeout_seconds",
    "invoke_sweep_doctor",
    "invoke_with_job_timeout",
    "is_local_loopback_slot",
    "is_slow_lane_slot",
    "lookup_observed_slot_latency_ms",
    "record_slot_timeout_cooldown",
    "remaining_deadline_seconds",
    "resolve_slow_lane_timeout",
    "slow_lane_timeout_headroom",
    "timeout_cooldown_key",
]
