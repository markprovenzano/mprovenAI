"""Per-job budget tracker isolation and rotated checker health tracking."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker

from .canary_eval import is_completed_canary_run
from .infra_faults import is_budget_exempt_infra_fault
from .runtime_policy import load_eval_runtime_policy

CHECKER_INFRA_REPEAT_LIMIT = int(load_eval_runtime_policy().checker_infra_repeat_limit)
PER_JOB_HALT_CONDITIONS: frozenset[str] = frozenset({"latency_cap_reached", "retry_cap_reached"})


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


def build_job_budget_tracker(
    sweep_tracker: CycleBudgetTracker | None,
) -> CycleBudgetTracker | None:
    """Create a fresh per-job tracker isolating ``max_retries`` from sibling sweep jobs."""
    if sweep_tracker is None:
        return None
    cfg = sweep_tracker.config
    return CycleBudgetTracker(
        CycleBudgetConfig(
            policy_id=cfg.policy_id,
            max_retries=cfg.max_retries,
            halt_conditions=("retry_cap_reached",) if cfg.max_retries is not None else (),
        )
    )


def rollup_job_budget(
    sweep_tracker: CycleBudgetTracker | None,
    job_tracker: CycleBudgetTracker | None,
    metric: Mapping[str, Any],
) -> None:
    """Roll one completed job's usage onto ``sweep_tracker`` without infra-fault halts."""
    if sweep_tracker is None:
        return
    raw_usage = job_tracker.snapshot().get("usage") if job_tracker is not None else None
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
    used_job = int(usage.get("iterations_used") or 0) > 0
    tokens = (
        int(usage.get("total_tokens_used") or 0)
        if used_job
        else int(metric.get("input_tokens") or 0) + int(metric.get("output_tokens") or 0)
    )
    cost = (
        float(usage.get("estimated_cost_usd") or 0.0)
        if used_job
        else float(metric.get("estimated_cost_usd") or 0.0)
    )
    latency = max(
        int(usage.get("max_observed_latency_ms") or 0) if used_job else 0,
        int(metric.get("latency_ms") or 0),
    )
    reason = str(metric.get("failure_reason") or "").strip()
    is_cooling_skip = (
        bool(metric.get("skipped_pool_cooling"))
        or bool(metric.get("skipped_slot_timeout_cooling"))
        or bool(metric.get("skipped_variant_quarantined"))
        or reason
        in {
            "skipped_pool_cooling",
            "skipped_slot_timeout_cooling",
            "skipped_variant_quarantined",
        }
    )
    transport_ok = (
        metric.get("status") == "ok"
        or is_budget_exempt_infra_fault(metric)
        or (bool(metric.get("deterministic_canary_graded")) and is_completed_canary_run(metric))
    )
    sweep_tracker.record_call(
        tokens=tokens,
        cost_usd=cost,
        latency_ms=latency,
        succeeded=transport_ok,
        is_retry=False,
        count_iteration=not is_cooling_skip,
    )


class CheckerHealth:
    """Thread-safe count of checker infrastructure faults during one sweep."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}
        self._excluded: set[str] = set()

    def excluded(self) -> set[str]:
        """Return checker slot ids that have repeated infrastructure faults."""
        with self._lock:
            return set(self._excluded)

    def note_infra(self, checker_id: str) -> None:
        """Count one infrastructure fault and exclude the checker once it repeats."""
        clean = checker_id.strip()
        if not clean:
            return
        with self._lock:
            count = self._counts.get(clean, 0) + 1
            self._counts[clean] = count
            if count >= CHECKER_INFRA_REPEAT_LIMIT:
                self._excluded.add(clean)


def replacement_checker(
    job: Mapping[str, Any], excluded: set[str], discovery: Mapping[str, Any]
) -> str:
    """Return the scheduled checker, or the next ready peer once it is excluded."""
    current = str(job["checker_slot_id"])
    if current not in excluded:
        return current
    ready = discovery.get("selected_slots") or discovery.get("all_ready_slots")
    if not isinstance(ready, Sequence) or isinstance(ready, str | bytes):
        return current
    drafter = str(job["slot_id"])
    blocked = {drafter, *excluded}
    pool = [str(slot) for slot in ready if str(slot) not in blocked]
    if not pool:
        return current
    offset = max(0, int(job.get("pass_index") or 1) - 1)
    return pool[offset % len(pool)]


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


__all__ = [
    "CHECKER_INFRA_REPEAT_LIMIT",
    "PER_JOB_HALT_CONDITIONS",
    "CheckerHealth",
    "build_job_budget_tracker",
    "collect_observed_slot_latencies",
    "lookup_observed_slot_latency_ms",
    "replacement_checker",
    "resolve_slow_lane_timeout",
    "rollup_job_budget",
    "slow_lane_timeout_headroom",
    "timeout_cooldown_key",
]
