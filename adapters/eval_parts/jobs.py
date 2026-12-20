"""Execute one scheduled eval job per drafter slot and skip repeated checker faults."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from adapters.model_check_parts.loop_fallback import _apply_secret_backend_override
from adapters.model_check_parts.telemetry_log import append_trajectory_jsonl

from . import benchmarks as _benchmarks
from .metrics import extract_run_metric, variant_step_name

CHECKER_INFRA_REPEAT_LIMIT = 2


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


def _prepared_job(job: Mapping[str, Any], health: CheckerHealth, ctx: Mapping[str, Any]) -> dict:
    updated = dict(job)
    if not ctx.get("rotate_checker"):
        return updated
    updated["checker_slot_id"] = replacement_checker(
        updated, health.excluded(), ctx.get("discovery") or {}
    )
    return updated


def _execute_job(
    job: Mapping[str, Any],
    *,
    ctx: Mapping[str, Any],
    health: CheckerHealth,
    local_lock: threading.Lock,
    log_lock: threading.Lock,
) -> dict[str, Any]:
    active = _prepared_job(job, health, ctx)
    slot_id, checker_id = str(active["slot_id"]), str(active["checker_slot_id"])
    case = active["case"]
    uses_local = slot_id in ctx["local_slot_set"] or checker_id in ctx["local_slot_set"]
    goal: dict[str, Any] = {"complexity": "standard"}
    if case.get("delegation_tier"):
        goal["delegation_tier"] = str(case["delegation_tier"])
    ovr_args = (ctx["models_catalog"], ctx["preferred_secret_backend"], ctx["backends"])
    local_models = ctx.get("resolved_local_models") or {}
    local_endpoints = ctx.get("resolved_local_endpoints") or {}
    upstream_ovr = active.get("upstream_model_override") or local_models.get(slot_id)
    base_d_ovr: dict[str, Any] = {}
    if upstream_ovr:
        base_d_ovr["upstream_model"] = str(upstream_ovr)
    if local_endpoints.get(slot_id):
        base_d_ovr["endpoint_url"] = str(local_endpoints[slot_id])
    base_c_ovr: dict[str, Any] = {}
    if local_models.get(checker_id):
        base_c_ovr["upstream_model"] = str(local_models[checker_id])
    if local_endpoints.get(checker_id):
        base_c_ovr["endpoint_url"] = str(local_endpoints[checker_id])
    step_name = str(case["step_name"])
    kw: dict[str, Any] = {
        **ctx["shared_loop_kwargs"],
        "drafter_slot_id": slot_id,
        "checker_slot_id": checker_id,
        "checker_prompt": str(case["checker_prompt"]),
        "step_name": variant_step_name(step_name)
        if active.get("upstream_model_override")
        else step_name,
        "expect_step_decision": bool(case.get("expect_step_decision")),
        "goal": goal,
        "drafter_overrides": _apply_secret_backend_override(slot_id, base_d_ovr or None, *ovr_args),
        "checker_overrides": _apply_secret_backend_override(
            checker_id, base_c_ovr or None, *ovr_args
        ),
        "expect_audit_verdict": True,
        "auto_probe": False,
    }
    runner = ctx["gate_loop_runner"]
    if uses_local:
        with local_lock:
            report = dict(runner(str(case["prompt"]), str(case["input_text"]), **kw))
    else:
        report = dict(runner(str(case["prompt"]), str(case["input_text"]), **kw))
    traj = report.get("rl_trajectory_record")
    if ctx["trajectory_log_path"] is not None and isinstance(traj, Mapping):
        with log_lock:
            append_trajectory_jsonl(
                ctx["trajectory_log_path"], traj, catalogs_dir=ctx.get("catalogs_dir")
            )
    metric = extract_run_metric(active, report)
    if ctx.get("rotate_checker") and metric.get("checker_infra"):
        health.note_infra(checker_id)
    return _benchmarks.attach_benchmark_grade(metric, active, report)


def run_scheduled_jobs(
    jobs: Sequence[Mapping[str, Any]], *, ctx: Mapping[str, Any], max_concurrency: int
) -> list[dict[str, Any]]:
    """Run each scheduled job once, retargeting rotated checkers that repeat faults."""
    if not jobs:
        return []
    health, local_lock, log_lock = CheckerHealth(), threading.Lock(), threading.Lock()
    with ThreadPoolExecutor(max_workers=min(max_concurrency, len(jobs))) as pool:
        futures = [
            pool.submit(
                _execute_job,
                job,
                ctx=ctx,
                health=health,
                local_lock=local_lock,
                log_lock=log_lock,
            )
            for job in jobs
        ]
        return [future.result() for future in futures]
