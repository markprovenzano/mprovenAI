"""In-sweep terminal-fault guards, per-job budgets, checker health, and trace enrichment."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker
from adapters.eval_parts.canaries.canary_eval import is_completed_canary_run
from adapters.eval_parts.execution.runtime_policy import load_eval_runtime_policy
from adapters.eval_parts.execution.slow_lane import (
    effective_job_timeout_seconds,
    invoke_with_job_timeout,
)
from adapters.eval_parts.faults.infra_faults import (
    BILLING_FAILURE_REASONS,
    TIMEOUT_FAILURE_REASONS,
    append_sweep_halt_trace,
    build_timeout_metric,
    is_budget_exempt_infra_fault,
)
from adapters.eval_parts.scheduling.dimension_ranking import replacement_checker
from adapters.eval_parts.scheduling.explore_state import sync_degraded_cooldowns_from_runs

CHECKER_INFRA_REPEAT_LIMIT = int(load_eval_runtime_policy().checker_infra_repeat_limit)

PER_JOB_HALT_CONDITIONS: frozenset[str] = frozenset({"latency_cap_reached", "retry_cap_reached"})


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


SHORT_CIRCUIT_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "UPSTREAM_PROVIDER_FAULT",
        "UPSTREAM_MODEL_DEPRECATED",
        "UPSTREAM_ACCESS_GATE",
        "SKIPPED_BY_MODALITY",
    }
)

RATE_LIMIT_SHORT_CIRCUIT_REASON = "rate_limit_short_circuit"

TIMEOUT_SHORT_CIRCUIT_REASON = "timeout_short_circuit"

_EVAL_RUNTIME_POLICY = load_eval_runtime_policy()

DEFAULT_VARIANT_RATE_LIMIT_THRESHOLD = int(_EVAL_RUNTIME_POLICY.variant_rate_limit_threshold)

DEFAULT_SLOT_RATE_LIMIT_THRESHOLD = int(_EVAL_RUNTIME_POLICY.slot_rate_limit_threshold)

DEFAULT_VARIANT_TIMEOUT_THRESHOLD = int(_EVAL_RUNTIME_POLICY.variant_timeout_threshold)

DEFAULT_SLOT_TIMEOUT_THRESHOLD = int(_EVAL_RUNTIME_POLICY.slot_timeout_threshold)

_HTTP_TOO_MANY_REQUESTS = 429

_VAGUE_LEGACY_FAILURE_IDS: frozenset[str] = frozenset(
    {"model_unavailable", "endpoint_unreachable", "provider_timeout", "billing_required"}
)


def _is_variant_target(job: Mapping[str, Any], metric: Mapping[str, Any], key: str) -> bool:
    return bool(
        job.get("is_exploration_variant")
        or metric.get("is_exploration_variant")
        or str(job.get("upstream_model_override") or "").strip()
        or str(metric.get("upstream_model_override") or "").strip()
        or "[" in key
    )


def _is_drafter_rate_limit(metric: Mapping[str, Any]) -> bool:
    if metric.get("fault_owner") == "checker" or metric.get("checker_infra"):
        return False
    reason = str(metric.get("failure_reason") or "").strip()
    return (
        bool(metric.get("rate_limited"))
        or reason == "rate_limit_exceeded"
        or metric.get("last_http_status") == _HTTP_TOO_MANY_REQUESTS
    )


def _is_drafter_timeout(metric: Mapping[str, Any]) -> bool:
    if metric.get("fault_owner") == "checker" or metric.get("checker_infra"):
        return False
    reason = str(metric.get("failure_reason") or "").strip()
    return bool(metric.get("job_timed_out")) or reason in TIMEOUT_FAILURE_REASONS


class SlotFaultShortCircuit:
    """Thread-safe in-sweep short-circuit tracker for degraded, billing, timeout, or 429 targets."""

    def __init__(
        self,
        *,
        variant_rate_limit_threshold: int = DEFAULT_VARIANT_RATE_LIMIT_THRESHOLD,
        slot_rate_limit_threshold: int = DEFAULT_SLOT_RATE_LIMIT_THRESHOLD,
        variant_timeout_threshold: int = DEFAULT_VARIANT_TIMEOUT_THRESHOLD,
        slot_timeout_threshold: int = DEFAULT_SLOT_TIMEOUT_THRESHOLD,
    ) -> None:
        self._lock = threading.Lock()
        self._tripped: dict[str, str] = {}
        self._skipped_counts: dict[str, int] = {}
        self._consecutive_429: dict[str, int] = {}
        self._consecutive_timeout: dict[str, int] = {}
        self._variant_rl_threshold = max(1, int(variant_rate_limit_threshold))
        self._slot_rl_threshold = max(1, int(slot_rate_limit_threshold))
        self._variant_to_threshold = max(1, int(variant_timeout_threshold))
        self._slot_to_threshold = max(1, int(slot_timeout_threshold))

    def target_key(self, job: Mapping[str, Any]) -> str:
        """Return canonical per-target key distinguishing base slots from variant overrides."""
        display = str(job.get("display_slot_id") or job.get("slot_id") or "").strip()
        return display

    def is_tripped(self, job: Mapping[str, Any]) -> bool:
        """Return True when this slot/variant already hit a terminal, timeout, or 429 fault."""
        key = self.target_key(job)
        with self._lock:
            return key in self._tripped

    def note_skipped(self, job: Mapping[str, Any]) -> None:
        """Increment skipped-job counter for an already short-circuited slot/variant."""
        key = self.target_key(job)
        with self._lock:
            self._skipped_counts[key] = self._skipped_counts.get(key, 0) + 1

    def _bump_consecutive(
        self, counter: dict[str, int], key: str, threshold: int, reason: str
    ) -> bool:
        with self._lock:
            hits = counter.get(key, 0) + 1
            counter[key] = hits
            if hits >= threshold:
                self._tripped[key] = reason
                return True
        return False

    def maybe_trip_from_metric(self, job: Mapping[str, Any], metric: Mapping[str, Any]) -> bool:
        """Short-circuit remaining sweep cases on terminal faults, repeated 429s, or timeouts."""
        key = self.target_key(job)
        if not key:
            return False
        if reason := _terminal_short_circuit_reason(metric):
            with self._lock:
                self._tripped[key] = reason
            return True
        is_var = _is_variant_target(job, metric, key)
        if _is_drafter_rate_limit(metric):
            th = self._variant_rl_threshold if is_var else self._slot_rl_threshold
            return self._bump_consecutive(
                self._consecutive_429, key, th, RATE_LIMIT_SHORT_CIRCUIT_REASON
            )
        if _is_drafter_timeout(metric):
            th = self._variant_to_threshold if is_var else self._slot_to_threshold
            return self._bump_consecutive(
                self._consecutive_timeout, key, th, TIMEOUT_SHORT_CIRCUIT_REASON
            )
        if metric.get("fault_owner") != "checker" and not metric.get("checker_infra"):
            with self._lock:
                self._consecutive_429[key] = 0
                self._consecutive_timeout[key] = 0
        return False

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return redacted summary of short-circuited targets and saved calls."""
        with self._lock:
            return {
                key: {"reason": reason, "skipped_jobs": self._skipped_counts.get(key, 0)}
                for key, reason in sorted(self._tripped.items())
            }


def _terminal_short_circuit_reason(metric: Mapping[str, Any]) -> str | None:
    if metric.get("fault_owner") == "checker" or metric.get("checker_infra"):
        return None
    fc = str(metric.get("fault_class") or "").strip().upper()
    if fc in SHORT_CIRCUIT_FAULT_CLASSES:
        return fc
    reason = str(metric.get("failure_reason") or "").strip()
    if metric.get("billing_required") or reason in BILLING_FAILURE_REASONS:
        return "BILLING_REQUIRED"
    if reason == "access_gated":
        return "UPSTREAM_ACCESS_GATE"
    if reason == "skipped_by_modality":
        return "SKIPPED_BY_MODALITY"
    return "UPSTREAM_MODEL_DEPRECATED" if metric.get("dead_model") else None


def _extract_case_skills(case: Mapping[str, Any], metric: Mapping[str, Any]) -> list[str]:
    raw_skills = case.get("skill_ids") or metric.get("skill_ids")
    if isinstance(raw_skills, Sequence) and not isinstance(raw_skills, str | bytes):
        return [str(s).strip() for s in raw_skills if str(s).strip()]
    single = case.get("skill_id")
    return [str(single).strip()] if isinstance(single, str) and single.strip() else []


def _build_skill_lift_payload(
    canary: Mapping[str, Any], pair_meta: Mapping[str, Any] | None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "canary_mode": str(canary.get("canary_mode") or "baseline"),
        "canary_label": str(canary.get("canary_label") or "clean"),
        "expected_verdict": str(canary.get("expected_verdict") or "approved"),
        "observed_verdict": str(canary.get("observed_verdict") or "unparsed"),
        "defect_caught": bool(canary.get("defect_caught", False)),
        "false_positive": bool(canary.get("false_positive", False)),
        "rubber_stamped": bool(canary.get("rubber_stamped", False)),
        "defect_taxonomy": [
            str(t).strip() for t in (canary.get("defect_taxonomy") or ()) if str(t).strip()
        ],
    }
    if isinstance(pair_meta, Mapping):
        fields = (
            "base_case_id",
            "pair_completed",
            "skill_lift_delta",
            "incomplete_pair_rate",
            "balanced_score",
            "false_positive_rate",
            "latency_delta_ms",
            "token_delta",
        )
        payload.update({f: pair_meta[f] for f in fields if pair_meta.get(f) is not None})
    return payload


def _attach_grade_and_load_fields(enriched: dict[str, Any], metric: Mapping[str, Any]) -> None:
    for flag_key in ("benchmark_passed", "screen_passed"):
        if isinstance(metric.get(flag_key), bool):
            enriched[flag_key] = metric[flag_key]
    load_state = metric.get("local_load_state")
    if isinstance(load_state, str) and load_state in {"preloaded_warm", "cold_load"}:
        enriched["local_load_state"] = load_state
        enriched["local_cold_load"] = load_state == "cold_load"
        overhead = metric.get("cold_load_overhead_ms")
        if isinstance(overhead, int) and not isinstance(overhead, bool) and overhead >= 0:
            enriched["cold_load_overhead_ms"] = overhead


def _attach_concrete_failure_reason(enriched: dict[str, Any], metric: Mapping[str, Any]) -> None:
    raw_reason = metric.get("failure_reason")
    if not isinstance(raw_reason, str) or not (reason := raw_reason.strip()):
        return
    if reason in _VAGUE_LEGACY_FAILURE_IDS:
        return
    existing = clean_failure_ids(enriched.get("failure_ids"))
    replaced = [reason if fid in _VAGUE_LEGACY_FAILURE_IDS else fid for fid in existing]
    if reason not in replaced:
        replaced.insert(0, reason)
    enriched["failure_ids"] = list(dict.fromkeys(replaced))


def enrich_trajectory_for_case(
    traj: Mapping[str, Any],
    case: Mapping[str, Any],
    metric: Mapping[str, Any],
    *,
    pair_meta: Mapping[str, Any] | None = None,
    panel_provider_diversity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach role, skill, canary skill-lift, diversity, and version provenance onto a trace."""
    enriched = dict(traj)
    for key in ("role_id", "tool_id", "input_format_id", "output_format_id"):
        val = case.get(key) or metric.get(key)
        if isinstance(val, str) and val.strip():
            enriched[key] = val.strip()
    if skills := _extract_case_skills(case, metric):
        enriched["skill_ids"] = skills
    if isinstance((canary := metric.get("canary_grade")), Mapping):
        enriched["skill_lift_telemetry"] = _build_skill_lift_payload(canary, pair_meta)
    if isinstance(panel_provider_diversity, Mapping):
        enriched["panel_provider_diversity"] = dict(panel_provider_diversity)
    if isinstance((vp := metric.get("version_provenance")), Mapping):
        enriched["version_provenance"] = dict(vp)
    _attach_grade_and_load_fields(enriched, metric)
    _attach_concrete_failure_reason(enriched, metric)
    return enriched


def resolve_job_timeout_seconds(
    ctx: Mapping[str, Any],
    tracker: CycleBudgetTracker | None,
    *,
    slot_id: str | None = None,
    is_cold_load: bool = False,
    role_overrides: Mapping[str, Any] | None = None,
) -> float | None:
    """Resolve per-job timeout keeping loopback local cold loads free of cloud clamping."""
    return effective_job_timeout_seconds(
        ctx, tracker, slot_id=slot_id, is_cold_load=is_cold_load, role_overrides=role_overrides
    )


def is_transport_fault(
    part: Mapping[str, Any], *, checker_infra_ids: frozenset[str], failure_id_fn: Any
) -> bool:
    """Return True when a role part reflects a transport or infrastructure failure."""
    if not part:
        return False
    fid = failure_id_fn(part)
    err = part.get("error")
    has_code = isinstance(err, Mapping) and err.get("status_code") is not None
    return fid in (checker_infra_ids | {"billing_required"}) or (
        part.get("status") != "ok" and (has_code or fid is not None)
    )


def classify_fault_owner(  # noqa: PLR0913
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any],
    gates: Mapping[str, Any],
    agreement: str,
    *,
    checker_infra_ids: frozenset[str],
    failure_id_fn: Any,
) -> str | None:
    """Attribute failure ownership to ``drafter``, ``checker``, ``both``, or ``None``."""
    d_err = drafter.get("status") != "ok"
    c_err = is_transport_fault(
        checker, checker_infra_ids=checker_infra_ids, failure_id_fn=failure_id_fn
    )
    if d_err and c_err:
        return "both"
    if d_err or (gates and not bool(gates.get("passed", True))):
        return "drafter"
    return "checker" if c_err else ("drafter" if agreement == "disagreement_flagged" else None)


def clean_failure_ids(raw: Any) -> list[str]:
    """Normalize a trajectory ``failure_ids`` list into stripped non-empty strings."""
    return [str(i).strip() for i in raw if str(i).strip()] if isinstance(raw, list) else []


def extract_case_dimension_fields(case: Mapping[str, Any]) -> dict[str, Any]:
    """Extract optional dimension identifier fields from one sweep case mapping."""
    return {
        k: case.get(k)
        for k in ("role_id", "skill_id", "tool_id", "input_format_id", "output_format_id")
    }


__all__ = [
    "CHECKER_INFRA_REPEAT_LIMIT",
    "CheckerHealth",
    "DEFAULT_SLOT_RATE_LIMIT_THRESHOLD",
    "DEFAULT_SLOT_TIMEOUT_THRESHOLD",
    "DEFAULT_VARIANT_RATE_LIMIT_THRESHOLD",
    "DEFAULT_VARIANT_TIMEOUT_THRESHOLD",
    "PER_JOB_HALT_CONDITIONS",
    "RATE_LIMIT_SHORT_CIRCUIT_REASON",
    "SHORT_CIRCUIT_FAULT_CLASSES",
    "SlotFaultShortCircuit",
    "TIMEOUT_SHORT_CIRCUIT_REASON",
    "append_sweep_halt_trace",
    "build_job_budget_tracker",
    "build_timeout_metric",
    "classify_fault_owner",
    "clean_failure_ids",
    "enrich_trajectory_for_case",
    "extract_case_dimension_fields",
    "invoke_with_job_timeout",
    "is_transport_fault",
    "replacement_checker",
    "resolve_job_timeout_seconds",
    "rollup_job_budget",
    "sync_degraded_cooldowns_from_runs",
]
