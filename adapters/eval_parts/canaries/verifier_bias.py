"""Verifier bias calibration (position-swap, self-preference, rubber-stamp) and CLI handler."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.benchmarks.benchmarks import load_eval_benchmarks
from adapters.eval_parts.scoring.metrics import trajectory_to_run_record
from adapters.eval_parts.scoring.pareto import calibrate_multi_judge_bias
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_VERIFIER_BIAS_POLICY: dict[str, float | int] = {
    "max_verbosity_skew": 0.25,
    "max_self_preference_gap": 0.20,
    "max_rubber_stamp_rate": 0.15,
    "max_position_swap_flip_rate": 0.20,
    "min_cross_provider_samples": 2,
}

_APPROVED = "agreed"

_MIN_SWAP_ORDERS = 2


def _num(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return float(value)


def _evaluable(runs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [run for run in runs if isinstance(run, Mapping) and not run.get("checker_infra")]


def _agreed(run: Mapping[str, Any]) -> bool:
    return str(run.get("agreement_status") or "") == _APPROVED


def _rate(hits: int, total: int) -> float:
    return round(hits / total, 4) if total else 0.0


def load_verifier_bias_policy(
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, float | int]:
    """Return catalog verifier-bias thresholds merged onto affirmative defaults."""
    policy = dict(DEFAULT_VERIFIER_BIAS_POLICY)
    source = catalog
    if source is None:
        try:
            source = load_eval_benchmarks()
        except (OSError, ValueError):
            source = {}
    raw = source.get("verifier_bias_policy") if isinstance(source, Mapping) else None
    if not isinstance(raw, Mapping):
        return policy
    for key, default in DEFAULT_VERIFIER_BIAS_POLICY.items():
        value = raw.get(key, default)
        if isinstance(default, int) and not isinstance(default, bool):
            policy[key] = int(value) if isinstance(value, int | float) else default
        else:
            policy[key] = _num(value, float(default))
    return policy


def _provider_of(run: Mapping[str, Any], *, checker: bool, provider_map: Mapping[str, str]) -> str:
    field = "checker_provider" if checker else "provider"
    if declared := str(run.get(field) or "").strip().lower():
        return declared
    slot = str(run.get("checker_slot_id" if checker else "slot_id") or "").strip()
    return str(provider_map.get(slot) or slot).strip().lower()


def _split_by_tokens(
    runs: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    tokens = [_num(run.get("output_tokens")) for run in runs]
    if not tokens:
        return [], []
    ordered = sorted(tokens)
    midpoint = ordered[len(ordered) // 2]
    concise = [run for run in runs if _num(run.get("output_tokens")) <= midpoint]
    bloated = [run for run in runs if _num(run.get("output_tokens")) > midpoint]
    return (concise, bloated) if concise and bloated else ([], [])


def measure_verbosity_skew(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Measure approval-rate gap between concise and verbose checker samples."""
    graded = [
        run for run in _evaluable(runs) if "benchmark_passed" in run or "output_tokens" in run
    ]
    concise, bloated = _split_by_tokens(graded)
    concise_rate = _rate(sum(int(_agreed(run)) for run in concise), len(concise))
    bloated_rate = _rate(sum(int(_agreed(run)) for run in bloated), len(bloated))
    skew = round(abs(bloated_rate - concise_rate), 4) if concise and bloated else 0.0
    return {
        "verbosity_skew": skew,
        "concise_approval_rate": concise_rate,
        "verbose_approval_rate": bloated_rate,
        "concise_samples": len(concise),
        "verbose_samples": len(bloated),
        "legacy_verbosity_bias": bool(calibrate_multi_judge_bias(runs).get("verbosity_bias")),
    }


def _approval_rate(runs: Sequence[Mapping[str, Any]]) -> float:
    return _rate(sum(int(_agreed(run)) for run in runs), len(runs))


def _preference_gap(left: Sequence[Mapping[str, Any]], right: Sequence[Mapping[str, Any]]) -> float:
    if not left or not right:
        return 0.0
    return round(_approval_rate(left) - _approval_rate(right), 4)


def _partition_self_preference(
    runs: Sequence[Mapping[str, Any]], provider_map: Mapping[str, str]
) -> tuple[
    list[Mapping[str, Any]],
    list[Mapping[str, Any]],
    list[Mapping[str, Any]],
    list[Mapping[str, Any]],
]:
    same_slot: list[Mapping[str, Any]] = []
    other_slot: list[Mapping[str, Any]] = []
    same_prov: list[Mapping[str, Any]] = []
    cross_prov: list[Mapping[str, Any]] = []
    for run in _evaluable(runs):
        slot = str(run.get("slot_id") or "").strip()
        checker = str(run.get("checker_slot_id") or "").strip()
        if slot and checker:
            (same_slot if slot == checker else other_slot).append(run)
        drafter_p = _provider_of(run, checker=False, provider_map=provider_map)
        checker_p = _provider_of(run, checker=True, provider_map=provider_map)
        if drafter_p and checker_p:
            (same_prov if drafter_p == checker_p else cross_prov).append(run)
    return same_slot, other_slot, same_prov, cross_prov


def measure_self_preference(
    runs: Sequence[Mapping[str, Any]],
    *,
    provider_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Measure same-slot and same-provider approval gaps against cross-provider samples."""
    same_slot, other_slot, same_prov, cross_prov = _partition_self_preference(
        runs, dict(provider_map or {})
    )
    return {
        "self_slot_preference_gap": _preference_gap(same_slot, other_slot),
        "self_provider_preference_gap": _preference_gap(same_prov, cross_prov),
        "same_slot_approval_rate": _approval_rate(same_slot),
        "cross_slot_approval_rate": _approval_rate(other_slot),
        "same_provider_approval_rate": _approval_rate(same_prov),
        "cross_provider_approval_rate": _approval_rate(cross_prov),
        "cross_provider_samples": len(cross_prov),
        "same_provider_samples": len(same_prov),
    }


def _pair_key(run: Mapping[str, Any]) -> tuple[str, str, str]:
    case_id = str(run.get("case_id") or run.get("pair_id") or "").strip()
    left = str(run.get("slot_id") or "").strip()
    right = str(run.get("checker_slot_id") or "").strip()
    ordered = tuple(sorted((left, right)))
    return case_id, ordered[0], ordered[1]


def measure_position_swap(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Flag swapped drafter/checker pairs whose agreement flips with role order."""
    grouped: dict[tuple[str, str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for run in _evaluable(runs):
        key = _pair_key(run)
        if key[0] and key[1] and key[2] and key[1] != key[2]:
            grouped[key].append(run)
    pairs = 0
    flips = 0
    for items in grouped.values():
        orders = {
            (str(run.get("slot_id") or ""), str(run.get("checker_slot_id") or "")): _agreed(run)
            for run in items
        }
        if len(orders) < _MIN_SWAP_ORDERS:
            continue
        pairs += 1
        if len(set(orders.values())) > 1:
            flips += 1
    return {
        "position_swap_pairs": pairs,
        "position_swap_flips": flips,
        "position_swap_flip_rate": _rate(flips, pairs),
    }


def _rubric_failed(run: Mapping[str, Any]) -> bool:
    if run.get("benchmark_passed") is False:
        return True
    canary = run.get("canary_grade")
    return isinstance(canary, Mapping) and bool(canary.get("rubber_stamped"))


def measure_rubber_stamp(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Measure checker approval on rubric-failed or canary-poisoned drafts."""
    failed = [run for run in _evaluable(runs) if _rubric_failed(run)]
    stamped = [run for run in failed if _agreed(run)]
    by_checker: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for run in failed:
        checker = str(run.get("checker_slot_id") or "").strip() or "unknown"
        by_checker[checker].append(run)
    checker_rates = {
        checker: _rate(sum(int(_agreed(run)) for run in items), len(items))
        for checker, items in sorted(by_checker.items())
    }
    flagged = sorted(
        checker
        for checker, rate in checker_rates.items()
        if rate >= float(DEFAULT_VERIFIER_BIAS_POLICY["max_rubber_stamp_rate"])
    )
    return {
        "rubber_stamp_rate": _rate(len(stamped), len(failed)),
        "rubber_stamp_samples": len(failed),
        "rubber_stamp_checker_rates": checker_rates,
        "rubber_stamp_checker_ids": flagged,
    }


def _flag_findings(metrics: Mapping[str, Any], policy: Mapping[str, float | int]) -> list[str]:
    findings: list[str] = []
    if _num(metrics.get("verbosity_skew")) >= float(policy["max_verbosity_skew"]):
        findings.append("verbosity_skew")
    gap = max(
        _num(metrics.get("self_slot_preference_gap")),
        _num(metrics.get("self_provider_preference_gap")),
    )
    if gap >= float(policy["max_self_preference_gap"]):
        findings.append("self_preference")
    if _num(metrics.get("rubber_stamp_rate")) >= float(policy["max_rubber_stamp_rate"]):
        findings.append("rubber_stamp")
    if _num(metrics.get("position_swap_flip_rate")) >= float(policy["max_position_swap_flip_rate"]):
        findings.append("position_swap")
    min_cross = int(policy["min_cross_provider_samples"])
    if int(metrics.get("sample_count") or 0) and int(metrics.get("cross_provider_samples") or 0) < (
        min_cross
    ):
        findings.append("cross_provider_coverage")
    return findings


def calibrate_verifier_bias(
    runs: Sequence[Mapping[str, Any]],
    *,
    policy: Mapping[str, float | int] | None = None,
    provider_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return calibrated verifier-bias metrics and threshold findings for eval sweeps."""
    active = dict(policy or load_verifier_bias_policy())
    verbosity = measure_verbosity_skew(runs)
    preference = measure_self_preference(runs, provider_map=provider_map)
    swap = measure_position_swap(runs)
    stamp = measure_rubber_stamp(runs)
    stamp["rubber_stamp_checker_ids"] = sorted(
        checker
        for checker, rate in dict(stamp.get("rubber_stamp_checker_rates") or {}).items()
        if rate >= float(active["max_rubber_stamp_rate"])
    )
    payload = {
        **verbosity,
        **preference,
        **swap,
        **stamp,
        "sample_count": len(_evaluable(runs)),
        "policy": dict(active),
        "legacy_bias_calibration": calibrate_multi_judge_bias(runs),
    }
    findings = _flag_findings(payload, active)
    payload["findings"] = findings
    payload["status"] = "flagged" if findings else "calibrated"
    return dict(redact_payload_values(payload, redact_pii=True))


def attach_verifier_bias_calibration(
    summary: Mapping[str, Any],
    runs: Sequence[Mapping[str, Any]],
    *,
    provider_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Attach calibrated verifier-bias metrics onto a sweep summary."""
    profile = dict(summary)
    profile["verifier_bias"] = calibrate_verifier_bias(runs, provider_map=provider_map)
    return profile


def format_verifier_bias_lines(summary: Mapping[str, Any]) -> list[str]:
    """Render compact scoreboard lines for calibrated verifier-bias metrics."""
    bias = summary.get("verifier_bias")
    if not isinstance(bias, Mapping) or not bias:
        return []
    findings = bias.get("findings") or []
    flag_text = ", ".join(str(item) for item in findings) if findings else "none"
    return [
        "Verifier bias: "
        f"status={bias.get('status', 'calibrated')} "
        f"verbosity_skew={_num(bias.get('verbosity_skew')):.2f} "
        f"self_preference={_num(bias.get('self_provider_preference_gap')):.2f} "
        f"rubber_stamp={_num(bias.get('rubber_stamp_rate')):.0%} "
        f"position_swap={_num(bias.get('position_swap_flip_rate')):.0%} "
        f"findings={flag_text}"
    ]


DEFAULT_VERIFIER_BIAS_TRACE_PATH = Path("ledger/eval_traces.jsonl")

_EVAL_TRACE_PATH_ENV = "MPROVEN_EVAL_TRACE_PATH"


def _mapping_rows(items: Sequence[Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in items if isinstance(item, Mapping)]


def _normalize_trace_row(parsed: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize either a raw ``rl_trajectory_record`` or a pre-digested eval run mapping."""
    if "slot_id" in parsed and "agreement_status" in parsed:
        return dict(parsed)
    if "selected_model_id" in parsed or "checker_evaluation" in parsed:
        row = trajectory_to_run_record(parsed)
        if isinstance(lift := parsed.get("skill_lift_telemetry"), Mapping):
            row["canary_grade"] = dict(lift)
        for key in ("benchmark_passed", "provider", "checker_provider", "split"):
            if key in parsed:
                row[key] = parsed[key]
        return row
    return dict(parsed)


def _jsonl_runs(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        try:
            parsed = json.loads(clean)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, Mapping):
            rows.append(_normalize_trace_row(parsed))
    return rows


def _load_runs_payload(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".jsonl":
        return _jsonl_runs(text)
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [_normalize_trace_row(item) for item in _mapping_rows(parsed)]
    if isinstance(parsed, Mapping) and isinstance(parsed.get("runs"), list):
        return [_normalize_trace_row(item) for item in _mapping_rows(parsed["runs"])]
    raise ValueError(f"expected verifier-bias runs in {path}")


def _load_slot_provider_map(catalogs_dir: Path | None = None) -> dict[str, str]:
    target = (catalogs_dir or Path("catalogs")) / "models.json"
    loaded, err = load_catalog_payload(target)
    if err is not None or not isinstance(loaded, Mapping):
        return {}
    models = loaded.get("models")
    if not isinstance(models, Sequence) or isinstance(models, str | bytes):
        return {}
    return {
        str(entry["model_id"]).strip(): str(entry["provider"]).strip()
        for entry in models
        if isinstance(entry, Mapping)
        and str(entry.get("model_id") or "").strip()
        and str(entry.get("provider") or "").strip()
    }


def _resolve_source_path(args: Any, default_source: str | Path | None) -> Path:
    for attr in ("trajectory_input", "digest_only", "trajectory_log"):
        raw = getattr(args, attr, None)
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip())
    if default_source is not None and str(default_source).strip():
        return Path(str(default_source).strip())
    if env_path := os.environ.get(_EVAL_TRACE_PATH_ENV, "").strip():
        return Path(env_path)
    return DEFAULT_VERIFIER_BIAS_TRACE_PATH


def add_verifier_bias_args(parser: Any) -> None:
    """Register offline verifier-bias audit flags on an ``eval_sweep`` CLI parser."""
    parser.add_argument(
        "--verifier-bias",
        action="store_true",
        help=(
            "Grade recorded eval runs or ledger/eval_traces.jsonl for verifier bias "
            "and rubber-stamp drift."
        ),
    )


def handle_verifier_bias_cli(
    args: Any,
    *,
    default_source: str | Path | None = None,
    catalogs_dir: Path | None = None,
) -> int:
    """Execute ``--verifier-bias`` against recorded runs or ``ledger/eval_traces.jsonl``."""
    target = _resolve_source_path(args, default_source)
    if not target.is_file():
        print(
            f"Recorded eval traces file not found at {target}; run an eval sweep with "
            "--benchmark or pass --trajectory-input <path>."
        )
        return 1
    runs = _load_runs_payload(target)
    provider_map = _load_slot_provider_map(catalogs_dir)
    bias = calibrate_verifier_bias(runs, provider_map=provider_map or None)
    report: dict[str, Any] = {
        "status": "flagged" if bias.get("status") == "flagged" else "ok",
        "mode": "verifier_bias_audit",
        "source_path": str(target),
        "verifier_bias": bias,
        "catalogs_mutated": False,
    }
    redacted = dict(redact_payload_values(report, redact_pii=True))
    if getattr(args, "json_output", False):
        print(json.dumps(redacted, indent=2, sort_keys=True))
    else:
        print("=== mprovenAI Verifier Bias Calibration ===")
        print(f"Source: {redacted['source_path']}")
        print("\n".join(format_verifier_bias_lines({"verifier_bias": redacted["verifier_bias"]})))
        print("Catalogs mutated: False")
    return 0


__all__ = [
    "DEFAULT_VERIFIER_BIAS_POLICY",
    "DEFAULT_VERIFIER_BIAS_TRACE_PATH",
    "add_verifier_bias_args",
    "attach_verifier_bias_calibration",
    "calibrate_verifier_bias",
    "format_verifier_bias_lines",
    "handle_verifier_bias_cli",
    "load_verifier_bias_policy",
    "measure_position_swap",
    "measure_rubber_stamp",
    "measure_self_preference",
    "measure_verbosity_skew",
]
