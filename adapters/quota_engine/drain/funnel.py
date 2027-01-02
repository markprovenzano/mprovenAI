"""Fast-fail discovery calibration funnel, graduation query, and Morning Brief helpers."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, assert_never

from adapters.quota_engine.drain.brief import append_brief_discovery_sections
from adapters.quota_engine.drain.outcomes import DrainOutcome, parse_drain_outcome
from adapters.quota_engine.drain.preflight import (
    did_drain_result_consume_call,
)
from adapters.quota_engine.drain.preflight import (
    summarize_funnel_runs as _summarize_funnel_runs,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

_REAL_WORK_GRADERS: frozenset[str] = frozenset(
    {"executable_code_patch", "tool_grounding", "strict_extraction"}
)


def _eval_benchmarks_doc(workspace_root: Path | None = None) -> Mapping[str, Any]:
    root = workspace_root or Path(".")
    loaded, err = load_catalog_payload(root / "catalogs" / "eval_benchmarks.json")
    return loaded if err is None and isinstance(loaded, Mapping) else {}


def _active_suite_ids(doc: Mapping[str, Any]) -> list[str]:
    return [
        sid
        for s in (doc.get("suites") or ())
        if isinstance(s, Mapping)
        and str(s.get("status") or "active").strip().lower() != "planned"
        and (sid := str(s.get("suite_id") or "").strip())
    ]


def load_real_work_suite_ids(workspace_root: Path | None = None) -> tuple[str, ...]:
    """Dynamically collect active Layer 2 real-work benchmark suite IDs from catalogs."""
    doc = _eval_benchmarks_doc(workspace_root)
    active = set(_active_suite_ids(doc))
    ordered: list[str] = []
    for case in doc.get("cases") or ():
        sid = str(case.get("suite_id") or "").strip() if isinstance(case, Mapping) else ""
        if not sid or sid not in active or sid in ordered:
            continue
        rubric = case.get("rubric")
        checks = rubric.get("checks") if isinstance(rubric, Mapping) else ()
        if any(
            isinstance(c, Mapping) and str(c.get("grader") or "") in _REAL_WORK_GRADERS
            for c in (checks or ())
        ):
            ordered.append(sid)
    return tuple(ordered)


def load_screen_suite_id(workspace_root: Path | None = None) -> str | None:
    """Return the first active lightweight screening suite outside Layer 2 real-work suites."""
    doc = _eval_benchmarks_doc(workspace_root)
    real_work = set(load_real_work_suite_ids(workspace_root))
    return next((sid for sid in _active_suite_ids(doc) if sid not in real_work), None)


@dataclass
class DiscoveryFunnelState:
    """Tracks Stage 1 screening, fast-fail rejections, and Stage 2 Layer 2 progression."""

    evaluated: set[str] = field(default_factory=set)
    screen_passed: set[str] = field(default_factory=set)
    fast_failed: set[str] = field(default_factory=set)
    infra_halted: set[str] = field(default_factory=set)
    real_work_idx: dict[str, int] = field(default_factory=dict)
    completed: set[str] = field(default_factory=set)

    def prepare_item(
        self, item: Mapping[str, Any], key: str, real_work_suites: Sequence[str]
    ) -> Mapping[str, Any] | None:
        """Annotate discovered candidates with Stage 1 or Stage 2 funnel metadata, or skip."""
        if not item.get("is_discovered_candidate"):
            return item
        if key in self.fast_failed or key in self.completed or key in self.infra_halted:
            return None
        if key not in self.screen_passed:
            return {**item, "funnel_stage": "screen", "real_work_suite_id": None}
        idx = self.real_work_idx.get(key, 0)
        suite_id = (
            real_work_suites[idx] if real_work_suites and idx < len(real_work_suites) else None
        )
        return {**item, "funnel_stage": "real_work", "real_work_suite_id": suite_id}

    def note_outcome(
        self,
        mkey: str,
        item: Mapping[str, Any],
        out: DrainOutcome | str,
        res: Mapping[str, Any],
        rw_suite_count: int,
    ) -> None:
        """Advance or fast-fail a discovered candidate without conflating infra faults."""
        if not item.get("is_discovered_candidate"):
            return
        outcome = parse_drain_outcome(out)
        if outcome is DrainOutcome.HALTED:
            self.infra_halted.add(mkey)
            return
        if outcome is not DrainOutcome.DONE:
            return
        self.evaluated.add(mkey)
        if str(item.get("funnel_stage") or "screen") == "screen":
            bad = res.get("screen_passed") is False or res.get("benchmark_passed") is False
            (self.fast_failed if bad else self.screen_passed).add(mkey)
            return
        nxt = self.real_work_idx.get(mkey, 0) + 1
        self.real_work_idx[mkey] = nxt
        if rw_suite_count > 0 and nxt >= rw_suite_count:
            self.completed.add(mkey)

    def as_metrics(self) -> dict[str, list[str]]:
        """Serialize sorted discovery funnel lists for drain session metrics."""
        return {
            "discovered_candidates_evaluated": sorted(self.evaluated),
            "discovered_candidates_screen_passed": sorted(self.screen_passed),
            "discovered_candidates_fast_failed": sorted(self.fast_failed),
        }


def run_discovered_calibrate_funnel(  # noqa: PLR0913
    item: Mapping[str, Any],
    cid: str | None,
    models: Any,
    backend: str | None,
    trace_log: Path | str | None,
    *,
    default_trace_log: Path,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Run fast-fail Stage 1 screening or Stage 2 Layer 2 real-work trials for a candidate."""
    from adapters.eval_sweep import run_eval_sweep  # noqa: PLC0415

    sid = str(item["slot_id"])
    upstream = str(item.get("upstream_model_override") or item.get("upstream_model") or "").strip()
    stage = str(item.get("funnel_stage") or "screen").strip().lower()
    is_rw = stage == "real_work"
    suite_id = (
        str(item.get("real_work_suite_id") or "").strip() or None
        if is_rw
        else load_screen_suite_id(workspace_root)
    )
    extra: dict[str, Any] = {}
    rem = item.get("remaining_session_budget")
    if isinstance(rem, int) and not isinstance(rem, bool) and rem > 0:
        extra["budget_config"] = {"max_iterations": rem}
    if isinstance(stop_ev := item.get("stop_event"), threading.Event):
        extra["stop_event"] = stop_ev
    if (deadline := item.get("deadline_utc")) is not None:
        extra["deadline_utc"] = deadline
        if callable(clk := item.get("deadline_clock")):
            extra["deadline_clock"] = clk
    rep = run_eval_sweep(
        explicit_slots=[],
        variants=[f"{sid}={upstream}"] if upstream else [],
        checker_slot_id=cid,
        passes=1,
        max_cases=2,
        max_concurrency=1,
        benchmark=True,
        suite_id=suite_id,
        split="all" if is_rw else "dev",
        targeting="coverage",
        preferred_secret_backend=backend,
        trajectory_log_path=trace_log or default_trace_log,
        models_catalog=models,
        **extra,
    )
    runs = [r for r in (rep.get("runs") or []) if isinstance(r, Mapping)]
    return _summarize_funnel_runs(runs, stage)


def query_drain_graduation_eligible(  # noqa: PLR0913
    *,
    workspace_root: Path | None = None,
    analytics_db_path: Path | str | None = None,
    provider_cache_path: Path | str | None = None,
    watchlist_path: Path | str | None = None,
    graduation_checker: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Query read-only warehouse self-graduation eligibility with zero catalog mutation."""
    if graduation_checker is not None:
        return [dict(r) for r in graduation_checker() if isinstance(r, Mapping)]
    from adapters.onboarding_parts.model_onboard_warehouse import (  # noqa: PLC0415
        query_warehouse_graduation_candidates,
    )

    eligible, _meta = query_warehouse_graduation_candidates(
        workspace_root or Path("."),
        analytics_db_path=analytics_db_path,
        provider_models_cache_path=provider_cache_path,
        watchlist_path=watchlist_path,
    )
    keys = ("provider", "upstream_model", "sample_count", "pass_rate")
    return [{k: r.get(k) for k in keys} for r in eligible]


def finalize_drain_metrics(
    plan: Mapping[str, Any],
    state: Any,
    *,
    interrupted: bool,
    opts: Mapping[str, Any],
    projector_fn: Callable[..., int],
) -> dict[str, Any]:
    """Project completed calibration trials and query read-only graduation candidates."""
    is_cal_mode = str(plan.get("mode") or "") in {"calibrate", "mixed"}
    wh_proj = opts.get("warehouse_projector")
    do_proj = is_cal_mode and (state.cal_trials > 0 or wh_proj is not None)
    proj = (
        projector_fn(
            trajectory_log_path=opts.get("trajectory_log_path"), warehouse_projector=wh_proj
        )
        if do_proj
        else 0
    )
    grad_fn = opts.get("graduation_checker")
    grad_models = (
        query_drain_graduation_eligible(
            workspace_root=opts.get("workspace_root"),
            analytics_db_path=opts.get("analytics_db_path"),
            provider_cache_path=opts.get("provider_cache_path"),
            watchlist_path=opts.get("watchlist_path"),
            graduation_checker=grad_fn,
        )
        if (is_cal_mode and (proj > 0 or grad_fn is not None or state.funnel.evaluated))
        else []
    )
    return state.metrics(proj, interrupted=interrupted, graduation_eligible=grad_models)


@dataclass
class DrainWaveState:
    """Mutable multi-wave drain progress, streaks, resets, and discovery funnel state."""

    done: int = 0
    skipped: int = 0
    spent: float = 0.0
    dispatched: int = 0
    waves: int = 0
    conc_batches: int = 0
    cal_trials: int = 0
    loc_idx: int = 0
    prev_local_ts: Any = None
    halted: list[str] = field(default_factory=list)
    streaks: dict[str, int] = field(default_factory=dict)
    checker_streaks: dict[str, int] = field(default_factory=dict)
    checker_skipped_models: list[str] = field(default_factory=list)
    by_prov: dict[str, int] = field(default_factory=dict)
    by_model: dict[str, int] = field(default_factory=dict)
    resets: set[str] = field(default_factory=set)
    post_reset_seen: set[str] = field(default_factory=set)
    lane_cursors: dict[str, int] = field(default_factory=dict)
    funnel: DiscoveryFunnelState = field(default_factory=DiscoveryFunnelState)

    def _apply_outcome(self, outcome: DrainOutcome, mkey: str, *, max_err: int) -> None:
        match outcome:
            case DrainOutcome.DONE:
                self.done += 1
            case DrainOutcome.HALTED:
                self.halted.append(mkey)
            case DrainOutcome.CHECKER_SKIPPED:
                if (
                    self.checker_streaks.get(mkey, 0) >= max_err
                    and mkey not in self.checker_skipped_models
                ):
                    self.checker_skipped_models.append(mkey)
            case DrainOutcome.FAILED | DrainOutcome.SKIP | DrainOutcome.POST_RESET_SKIP:
                pass
            case _ as unreachable:
                assert_never(unreachable)

    def note(  # noqa: PLR0913
        self,
        item: Mapping[str, Any],
        out: DrainOutcome | str,
        cost: float,
        res: Mapping[str, Any],
        *,
        rw_suite_count: int = 0,
        max_err: int = 3,
    ) -> None:
        mkey, prov = f"{item['provider']}:{item['upstream_model']}", str(item["provider"])
        outcome = parse_drain_outcome(out)
        trials = max(0, int(res.get("trials_recorded") or 0))
        self._apply_outcome(outcome, mkey, max_err=max_err)
        if did_drain_result_consume_call(outcome, res):
            calls = max(1, trials)
            self.spent += max(cost, float(res.get("cost_usd") or 0.0))
            self.by_prov[prov] = self.by_prov.get(prov, 0) + calls
            self.by_model[mkey] = self.by_model.get(mkey, 0) + calls
            self.cal_trials += trials
        self.funnel.note_outcome(mkey, item, outcome, res, rw_suite_count)

    def metrics(
        self,
        projected: int,
        *,
        interrupted: bool = False,
        graduation_eligible: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "jobs_completed": self.done,
            "post_reset_skipped": self.skipped,
            "infra_halted_models": self.halted,
            "checker_skipped_models": list(self.checker_skipped_models),
            "estimated_cost_usd": round(self.spent, 6),
            "calls_by_provider": self.by_prov,
            "calls_by_model": self.by_model,
            "resets_crossed": sorted(self.resets),
            "waves_executed": self.waves,
            "concurrent_batches_executed": self.conc_batches,
            "warehouse_trials_projected": projected,
            **self.funnel.as_metrics(),
            "graduation_eligible_models": [dict(g) for g in graduation_eligible],
            "interactive_reserve_restored": True,
        }
        if interrupted:
            payload["interrupted"] = True
        return payload


__all__ = [
    "DiscoveryFunnelState",
    "DrainWaveState",
    "append_brief_discovery_sections",
    "finalize_drain_metrics",
    "load_real_work_suite_ids",
    "load_screen_suite_id",
    "query_drain_graduation_eligible",
    "run_discovered_calibrate_funnel",
]
