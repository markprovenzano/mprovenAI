"""Rolling held-out silent-drift detection and benchmark baseline sync."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.benchmarks.benchmarks import load_eval_benchmarks
from adapters.eval_parts.scoring.baseline import (
    baseline_file,
    compare_eval_baseline,
    load_eval_baseline,
    save_eval_baseline,
)
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_SILENT_DRIFT_POLICY: dict[str, float | int] = {
    "max_held_out_pass_drop": 0.05,
    "max_disagreement_rise": 0.10,
    "rolling_window": 5,
    "silent_overall_pass_slack": 0.02,
}

_DISAGREED = frozenset({"disagreement_flagged", "blocked"})


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return float(value)


def load_silent_drift_policy(
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, float | int]:
    """Return catalog silent-drift thresholds merged onto affirmative defaults."""
    policy = dict(DEFAULT_SILENT_DRIFT_POLICY)
    source = catalog
    if source is None:
        try:
            source = load_eval_benchmarks()
        except (OSError, ValueError):
            source = {}
    raw = source.get("silent_drift_policy") if isinstance(source, Mapping) else None
    if not isinstance(raw, Mapping):
        return policy
    for key, default in DEFAULT_SILENT_DRIFT_POLICY.items():
        value = raw.get(key, default)
        if isinstance(default, int) and not isinstance(default, bool):
            policy[key] = int(value) if isinstance(value, int | float) else default
        else:
            policy[key] = _num(value, float(default))
    return policy


def _disagreed(run: Mapping[str, Any]) -> bool:
    return str(run.get("agreement_status") or "") in _DISAGREED


def disagreement_rate(runs: Sequence[Mapping[str, Any]], *, split: str | None = None) -> float:
    """Return the checker disagreement rate for optional ``dev`` or ``held_out`` splits."""
    graded = [
        run
        for run in runs
        if isinstance(run, Mapping)
        and not run.get("checker_infra")
        and (split is None or str(run.get("split") or "dev") == split)
    ]
    if not graded:
        return 0.0
    return round(sum(int(_disagreed(run)) for run in graded) / len(graded), 4)


def attach_held_out_drift_metrics(
    summary: Mapping[str, Any], runs: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Attach disagreement rates used by the silent-drift guard."""
    payload = dict(summary)
    payload["disagreement_rate"] = disagreement_rate(runs)
    held = disagreement_rate(runs, split="held_out")
    if any(str(run.get("split") or "") == "held_out" for run in runs if isinstance(run, Mapping)):
        payload["held_out_disagreement_rate"] = held
    return payload


def _rolling_mean(values: Sequence[float]) -> float:
    clean = [float(item) for item in values]
    return round(sum(clean) / len(clean), 4) if clean else 0.0


def update_rolling_held_out_history(
    summary: Mapping[str, Any],
    previous: Mapping[str, Any] | None,
    *,
    policy: Mapping[str, float | int] | None = None,
) -> dict[str, Any]:
    """Append current held-out rates onto a bounded rolling history."""
    active = dict(policy or load_silent_drift_policy())
    window = max(1, int(active["rolling_window"]))
    payload = dict(summary)
    prior = previous or {}
    pass_hist = [float(item) for item in list(prior.get("rolling_held_out_pass_rates") or [])]
    disagree_hist = [
        float(item) for item in list(prior.get("rolling_held_out_disagreement_rates") or [])
    ]
    if payload.get("held_out_pass_rate") is not None:
        pass_hist.append(_num(payload.get("held_out_pass_rate")))
    if payload.get("held_out_disagreement_rate") is not None:
        disagree_hist.append(_num(payload.get("held_out_disagreement_rate")))
    payload["rolling_held_out_pass_rates"] = pass_hist[-window:]
    payload["rolling_held_out_disagreement_rates"] = disagree_hist[-window:]
    if payload["rolling_held_out_pass_rates"]:
        payload["rolling_held_out_pass_rate"] = _rolling_mean(
            payload["rolling_held_out_pass_rates"]
        )
    if payload["rolling_held_out_disagreement_rates"]:
        payload["rolling_held_out_disagreement_rate"] = _rolling_mean(
            payload["rolling_held_out_disagreement_rates"]
        )
    return payload


def evaluate_silent_drift(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    policy: Mapping[str, float | int] | None = None,
) -> dict[str, Any]:
    """Flag silent held-out pass-rate drops and disagreement-rate rises against a baseline."""
    active = dict(policy or load_silent_drift_policy())
    findings: list[str] = []
    current_held = current.get("rolling_held_out_pass_rate", current.get("held_out_pass_rate"))
    base_held = baseline.get("rolling_held_out_pass_rate", baseline.get("held_out_pass_rate"))
    held_drop = 0.0
    if isinstance(current_held, int | float) and isinstance(base_held, int | float):
        held_drop = round(float(base_held) - float(current_held), 4)
        if held_drop > float(active["max_held_out_pass_drop"]):
            findings.append(
                f"held_out pass rate {float(current_held):.0%} is below the saved baseline "
                f"{float(base_held):.0%}"
            )
    current_dis = current.get(
        "rolling_held_out_disagreement_rate",
        current.get("held_out_disagreement_rate", current.get("disagreement_rate")),
    )
    base_dis = baseline.get(
        "rolling_held_out_disagreement_rate",
        baseline.get("held_out_disagreement_rate", baseline.get("disagreement_rate")),
    )
    disagree_rise = 0.0
    if isinstance(current_dis, int | float) and isinstance(base_dis, int | float):
        disagree_rise = round(float(current_dis) - float(base_dis), 4)
        if disagree_rise > float(active["max_disagreement_rise"]):
            findings.append(
                f"held_out disagreement rate {float(current_dis):.0%} exceeds the saved baseline "
                f"{float(base_dis):.0%}"
            )
    overall_drop = _num(baseline.get("pass_rate")) - _num(current.get("pass_rate"))
    silent = bool(findings) and overall_drop <= float(active["silent_overall_pass_slack"])
    status = "silent_drift" if silent else ("drift" if findings else "matched")
    return dict(
        redact_payload_values(
            {
                "silent_drift_status": status,
                "silent_drift": silent,
                "held_out_pass_drop": held_drop,
                "disagreement_rise": disagree_rise,
                "findings": findings,
                "policy": dict(active),
            },
            redact_pii=True,
        )
    )


def format_silent_drift_lines(summary: Mapping[str, Any]) -> list[str]:
    """Render compact scoreboard lines for silent held-out drift."""
    drift = summary.get("silent_drift_report")
    if not isinstance(drift, Mapping) or not drift:
        status = str(summary.get("silent_drift_status") or "").strip()
        return [f"Silent-drift guard: {status}"] if status else []
    findings = drift.get("findings") or []
    lines = [
        "Silent-drift guard: "
        f"status={drift.get('silent_drift_status', 'matched')} "
        f"held_out_drop={_num(drift.get('held_out_pass_drop')):.0%} "
        f"disagreement_rise={_num(drift.get('disagreement_rise')):.0%}"
    ]
    lines.extend(f"- {item}" for item in list(findings)[:4])
    return lines


def sync_benchmark_baseline_and_silent_drift(report: dict[str, Any], *, save: bool) -> None:
    """Compare or save a scope-isolated baseline and attach silent-drift findings."""
    summary = report.get("benchmark")
    if not isinstance(summary, dict):
        return
    scope = str(summary.get("scope") or report.get("scope") or "all").strip().lower() or "all"
    summary["scope"] = scope
    path = baseline_file(str(summary.get("suite_id") or "all"), scope=scope)
    previous = load_eval_baseline(path)
    summary.update(update_rolling_held_out_history(summary, previous))
    if save:
        saved_path = str(save_eval_baseline(summary, path))
        summary.update({"baseline_status": "saved", "baseline_path": saved_path})
        report["baseline_path"] = saved_path
        return
    summary["baseline_path"] = str(path)
    if previous is None:
        summary["baseline_status"] = "absent"
        summary["silent_drift_status"] = "absent"
        return
    summary.update(compare_eval_baseline(summary, previous))
    drift = evaluate_silent_drift(summary, previous)
    summary["silent_drift_report"] = drift
    summary["silent_drift_status"] = drift.get("silent_drift_status")
    if drift.get("findings"):
        existing = list(summary.get("regressions") or [])
        summary["regressions"] = list(dict.fromkeys([*existing, *list(drift["findings"])]))
        if summary.get("baseline_status") == "matched":
            summary["baseline_status"] = "regressed"


__all__ = [
    "DEFAULT_SILENT_DRIFT_POLICY",
    "attach_held_out_drift_metrics",
    "disagreement_rate",
    "evaluate_silent_drift",
    "format_silent_drift_lines",
    "load_silent_drift_policy",
    "sync_benchmark_baseline_and_silent_drift",
    "update_rolling_held_out_history",
]
