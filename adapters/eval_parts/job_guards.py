"""In-sweep terminal-fault short-circuiting, per-job timeout helpers, and trace enrichment."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.eval_parts.explore_state import (
    clear_degraded_cooldown,
    load_explore_state,
    record_degraded_cooldown,
    resolve_explore_state_path,
    revoke_retired_clearance,
    save_explore_state,
)
from adapters.eval_parts.infra_faults import append_sweep_halt_trace, build_timeout_metric
from adapters.eval_parts.runtime_policy import load_eval_runtime_policy
from adapters.eval_parts.slow_lane import effective_job_timeout_seconds, invoke_with_job_timeout
from adapters.model_check_parts.fault_classification import INTERNAL_FAULT_CLASSES

SHORT_CIRCUIT_FAULT_CLASSES: frozenset[str] = frozenset(
    {"UPSTREAM_PROVIDER_FAULT", "UPSTREAM_MODEL_DEPRECATED", "UPSTREAM_ACCESS_GATE"}
)
RATE_LIMIT_SHORT_CIRCUIT_REASON = "rate_limit_short_circuit"
TIMEOUT_SHORT_CIRCUIT_REASON = "timeout_short_circuit"
_EVAL_RUNTIME_POLICY = load_eval_runtime_policy()
DEFAULT_VARIANT_RATE_LIMIT_THRESHOLD = int(_EVAL_RUNTIME_POLICY.variant_rate_limit_threshold)
DEFAULT_SLOT_RATE_LIMIT_THRESHOLD = int(_EVAL_RUNTIME_POLICY.slot_rate_limit_threshold)
DEFAULT_VARIANT_TIMEOUT_THRESHOLD = int(_EVAL_RUNTIME_POLICY.variant_timeout_threshold)
DEFAULT_SLOT_TIMEOUT_THRESHOLD = int(_EVAL_RUNTIME_POLICY.slot_timeout_threshold)
_HTTP_NOT_FOUND = 404
_HTTP_TOO_MANY_REQUESTS = 429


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
    return bool(metric.get("job_timed_out")) or reason == "provider_timeout"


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
    if metric.get("billing_required") or reason == "billing_required":
        return "BILLING_REQUIRED"
    if reason == "access_gated":
        return "UPSTREAM_ACCESS_GATE"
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
    load_state = metric.get("local_load_state")
    if isinstance(load_state, str) and load_state in {"preloaded_warm", "cold_load"}:
        enriched["local_load_state"] = load_state
        enriched["local_cold_load"] = load_state == "cold_load"
        overhead = metric.get("cold_load_overhead_ms")
        if isinstance(overhead, int) and not isinstance(overhead, bool) and overhead >= 0:
            enriched["cold_load_overhead_ms"] = overhead
    return enriched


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
    is_missing_404 = (
        bool(run.get("dead_model"))
        or reason_slug == "http_404"
        or run.get("last_http_status") == _HTTP_NOT_FOUND
    ) and fc not in INTERNAL_FAULT_CLASSES
    if (
        fc in {"UPSTREAM_PROVIDER_FAULT", "UPSTREAM_ACCESS_GATE", "UPSTREAM_MODEL_DEPRECATED"}
        or is_missing_404
    ):
        eff_fc = fc or "UPSTREAM_MODEL_DEPRECATED"
        reason = str(run.get("last_error_reason") or reason_slug or "")
        revoked = revoke_retired_clearance(state, provider=prov, upstream_model=up)
        recorded = record_degraded_cooldown(
            state, provider=prov, upstream_model=up, reason=reason, fault_class=eff_fc, now=now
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
    """Persist 24h degraded cooldowns for ``UPSTREAM_PROVIDER_FAULT`` and clear recovered ones."""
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


__all__ = [
    "DEFAULT_SLOT_RATE_LIMIT_THRESHOLD",
    "DEFAULT_SLOT_TIMEOUT_THRESHOLD",
    "DEFAULT_VARIANT_RATE_LIMIT_THRESHOLD",
    "DEFAULT_VARIANT_TIMEOUT_THRESHOLD",
    "RATE_LIMIT_SHORT_CIRCUIT_REASON",
    "SHORT_CIRCUIT_FAULT_CLASSES",
    "TIMEOUT_SHORT_CIRCUIT_REASON",
    "SlotFaultShortCircuit",
    "append_sweep_halt_trace",
    "build_timeout_metric",
    "enrich_trajectory_for_case",
    "invoke_with_job_timeout",
    "resolve_job_timeout_seconds",
    "sync_degraded_cooldowns_from_runs",
]
