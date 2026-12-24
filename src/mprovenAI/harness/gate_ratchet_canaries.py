"""Canary pass/fail fixture contracts and shadow-mode gate rollout evaluation.

Validates candidate deterministic gates against golden pass fixtures (measuring
false-positive rates), fail fixtures (measuring false-negative rates), and clean
golden trajectories in shadow mode ahead of blocking promotion.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.policy.ratchet_fixtures import (
    SUPPORTED_CANARY_GATE_TYPES,
    CanaryEvaluator,
    evaluate_candidate_gate_on_fixture,
    trajectory_shadow_fixture,
)

DEFAULT_MAX_FALSE_POSITIVE_RATE = 0.0
DEFAULT_MAX_FALSE_NEGATIVE_RATE = 0.0
DEFAULT_MAX_GOLDEN_FP_RATE = 0.0


def _is_rate_number(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0.0 <= float(value) <= 1.0
    )


def _resolve_thresholds(canary_suite: Mapping[str, Any]) -> tuple[float, float, float, list[str]]:
    """Extract and validate false-positive, false-negative, and golden-FP ceilings."""
    nested = canary_suite.get("thresholds")
    src: Mapping[str, Any] = nested if isinstance(nested, Mapping) else canary_suite
    defaults = (
        ("max_false_positive_rate", DEFAULT_MAX_FALSE_POSITIVE_RATE),
        ("max_false_negative_rate", DEFAULT_MAX_FALSE_NEGATIVE_RATE),
        ("max_golden_trajectory_false_positive_rate", DEFAULT_MAX_GOLDEN_FP_RATE),
    )
    resolved: list[float] = []
    errors: list[str] = []
    for key, default_val in defaults:
        raw = src.get(key, canary_suite.get(key, default_val))
        if not _is_rate_number(raw):
            errors.append(f"{key}: expected numeric rate in [0.0, 1.0]")
            resolved.append(default_val)
        else:
            resolved.append(float(raw))
    return resolved[0], resolved[1], resolved[2], errors


def _validate_fixture_list(
    raw_items: Any,
    *,
    label: str,
    min_count: int,
    seen_ids: set[str],
) -> list[str]:
    """Validate one canary fixture array for required fields, payload/text, and unique IDs."""
    if not isinstance(raw_items, list) or len(raw_items) < max(1, int(min_count)):
        return [f"{label}: requires at least {max(1, int(min_count))} fixture(s)"]
    errors: list[str] = []
    for index, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            errors.append(f"{label}[{index}]: expected mapping")
            continue
        fid = str(item.get("fixture_id") or "").strip()
        if not fid:
            errors.append(f"{label}[{index}]: missing non-blank fixture_id")
        elif fid in seen_ids:
            errors.append(f"{label}[{index}]: duplicate fixture_id {fid!r}")
        else:
            seen_ids.add(fid)
        desc = item.get("description")
        if not isinstance(desc, str) or not desc.strip():
            errors.append(f"{label}[{index}]: missing non-blank description")
        if not isinstance(item.get("text"), str) and not isinstance(item.get("payload"), Mapping):
            errors.append(f"{label}[{index}]: requires text and/or payload")
    return errors


def validate_gate_ratchet_canary_contract(
    canary_suite: Any,
    *,
    min_pass_fixtures: int = 1,
    min_fail_fixtures: int = 1,
) -> list[str]:
    """Validate a candidate gate-ratchet canary pass/fail fixture contract."""
    if not isinstance(canary_suite, Mapping):
        return ["canary_suite: expected mapping"]
    errors: list[str] = []
    seen_ids: set[str] = set()
    errors.extend(
        _validate_fixture_list(
            canary_suite.get("pass_fixtures"),
            label="pass_fixtures",
            min_count=min_pass_fixtures,
            seen_ids=seen_ids,
        )
    )
    errors.extend(
        _validate_fixture_list(
            canary_suite.get("fail_fixtures"),
            label="fail_fixtures",
            min_count=min_fail_fixtures,
            seen_ids=seen_ids,
        )
    )
    _, _, _, thresh_errors = _resolve_thresholds(canary_suite)
    errors.extend(thresh_errors)
    return errors


def _run_fixture_group(
    candidate_gate: Mapping[str, Any],
    fixtures: Sequence[Mapping[str, Any]],
    *,
    expect_hit: bool,
    base_dir: Path,
    evaluator: CanaryEvaluator | None,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Run one fixture group and return ``(results, mismatch_count, eval_errors)``."""
    results: list[dict[str, Any]] = []
    mismatches = 0
    eval_errors: list[str] = []
    for fixture in fixtures:
        outcome = evaluate_candidate_gate_on_fixture(
            candidate_gate, fixture, base_dir=base_dir, evaluator=evaluator
        )
        outcome["expected_hit"] = expect_hit
        if outcome["eval_error"]:
            eval_errors.append(f"{outcome['fixture_id']}: {outcome['eval_error']}")
            outcome["passed"] = False
            mismatches += 1
        else:
            matched = bool(outcome["hit"]) is expect_hit
            outcome["passed"] = matched
            if not matched:
                mismatches += 1
        results.append(outcome)
    return results, mismatches, eval_errors


def _collect_hold_reasons(  # noqa: PLR0913
    *,
    fp_rate: float,
    fn_rate: float,
    golden_fp_rate: float,
    max_fp: float,
    max_fn: float,
    max_golden_fp: float,
    eval_errors: Sequence[str],
) -> list[str]:
    reasons: list[str] = list(eval_errors)
    if fp_rate > max_fp:
        reasons.append(f"False-positive rate {fp_rate:.4f} exceeded ceiling {max_fp:.4f}.")
    if fn_rate > max_fn:
        reasons.append(f"False-negative rate {fn_rate:.4f} exceeded ceiling {max_fn:.4f}.")
    if golden_fp_rate > max_golden_fp:
        reasons.append(
            f"Golden-trajectory false-positive rate {golden_fp_rate:.4f} exceeded "
            f"ceiling {max_golden_fp:.4f}."
        )
    return reasons


def _contract_hold_result(
    target_gate: str, max_fp: float, max_fn: float, errors: list[str]
) -> dict[str, Any]:
    return {
        "status": "held",
        "passed": False,
        "promotion_decision": "hold",
        "rollout_mode": "shadow",
        "target_gate": target_gate,
        "pass_fixtures_total": 0,
        "fail_fixtures_total": 0,
        "true_negatives": 0,
        "false_positives": 0,
        "true_positives": 0,
        "false_negatives": 0,
        "false_positive_rate": 1.0,
        "false_negative_rate": 1.0,
        "max_false_positive_rate": max_fp,
        "max_false_negative_rate": max_fn,
        "golden_trajectories_checked": 0,
        "golden_trajectory_false_positives": 0,
        "golden_trajectory_false_positive_rate": 0.0,
        "hold_reasons": errors,
        "fixture_results": [],
        "golden_trajectory_results": [],
        "catalogs_mutated": False,
    }


def evaluate_gate_ratchet_canaries(  # noqa: PLR0913
    candidate_gate: Mapping[str, Any],
    canary_suite: Mapping[str, Any],
    *,
    golden_trajectories: Sequence[Mapping[str, Any]] | None = None,
    base_dir: Path = Path("."),
    evaluator: CanaryEvaluator | None = None,
    min_pass_fixtures: int = 1,
    min_fail_fixtures: int = 1,
) -> dict[str, Any]:
    """Evaluate a candidate gate in shadow mode against pass/fail canaries and golden traces."""
    target_gate = str(
        candidate_gate.get("check_id") or canary_suite.get("target_gate") or "candidate_gate"
    ).strip()
    contract_errors = validate_gate_ratchet_canary_contract(
        canary_suite, min_pass_fixtures=min_pass_fixtures, min_fail_fixtures=min_fail_fixtures
    )
    max_fp, max_fn, max_golden_fp, _ = _resolve_thresholds(
        canary_suite if isinstance(canary_suite, Mapping) else {}
    )
    if contract_errors:
        return _contract_hold_result(target_gate, max_fp, max_fn, contract_errors)

    pass_fixtures = list(canary_suite["pass_fixtures"])
    fail_fixtures = list(canary_suite["fail_fixtures"])
    pass_results, fp_count, pass_errs = _run_fixture_group(
        candidate_gate, pass_fixtures, expect_hit=False, base_dir=base_dir, evaluator=evaluator
    )
    fail_results, fn_count, fail_errs = _run_fixture_group(
        candidate_gate, fail_fixtures, expect_hit=True, base_dir=base_dir, evaluator=evaluator
    )
    golden_fixtures = [
        fix
        for traj in (golden_trajectories or ())
        if isinstance(traj, Mapping)
        and (
            fix := trajectory_shadow_fixture(
                candidate_gate, traj, has_custom_evaluator=evaluator is not None
            )
        )
        is not None
    ]
    golden_results, golden_fp, golden_errs = _run_fixture_group(
        candidate_gate, golden_fixtures, expect_hit=False, base_dir=base_dir, evaluator=evaluator
    )
    fp_rate = round(fp_count / len(pass_fixtures), 4)
    fn_rate = round(fn_count / len(fail_fixtures), 4)
    golden_fp_rate = round(golden_fp / len(golden_fixtures), 4) if golden_fixtures else 0.0
    hold_reasons = _collect_hold_reasons(
        fp_rate=fp_rate,
        fn_rate=fn_rate,
        golden_fp_rate=golden_fp_rate,
        max_fp=max_fp,
        max_fn=max_fn,
        max_golden_fp=max_golden_fp,
        eval_errors=[*pass_errs, *fail_errs, *golden_errs],
    )
    passed = not hold_reasons
    return {
        "status": "passed" if passed else "held",
        "passed": passed,
        "promotion_decision": "promote" if passed else "hold",
        "rollout_mode": "shadow",
        "target_gate": target_gate,
        "pass_fixtures_total": len(pass_fixtures),
        "fail_fixtures_total": len(fail_fixtures),
        "true_negatives": len(pass_fixtures) - fp_count,
        "false_positives": fp_count,
        "true_positives": len(fail_fixtures) - fn_count,
        "false_negatives": fn_count,
        "false_positive_rate": fp_rate,
        "false_negative_rate": fn_rate,
        "max_false_positive_rate": max_fp,
        "max_false_negative_rate": max_fn,
        "golden_trajectories_checked": len(golden_fixtures),
        "golden_trajectory_false_positives": golden_fp,
        "golden_trajectory_false_positive_rate": golden_fp_rate,
        "hold_reasons": hold_reasons,
        "fixture_results": [*pass_results, *fail_results],
        "golden_trajectory_results": golden_results,
        "catalogs_mutated": False,
    }


def build_shadow_evaluation_summary(evaluation: Mapping[str, Any]) -> dict[str, Any]:
    """Extract a schema-valid ``shadow_evaluation`` object for ``gate_ratchet_record.json``."""
    return {
        "mode": "shadow",
        "passed": bool(evaluation.get("passed")),
        "promotion_decision": (
            "promote" if evaluation.get("promotion_decision") == "promote" else "hold"
        ),
        "pass_fixtures_total": int(evaluation.get("pass_fixtures_total") or 0),
        "fail_fixtures_total": int(evaluation.get("fail_fixtures_total") or 0),
        "false_positives": int(evaluation.get("false_positives") or 0),
        "false_negatives": int(evaluation.get("false_negatives") or 0),
        "false_positive_rate": float(evaluation.get("false_positive_rate") or 0.0),
        "false_negative_rate": float(evaluation.get("false_negative_rate") or 0.0),
        "max_false_positive_rate": float(evaluation.get("max_false_positive_rate") or 0.0),
        "max_false_negative_rate": float(evaluation.get("max_false_negative_rate") or 0.0),
        "golden_trajectories_checked": int(evaluation.get("golden_trajectories_checked") or 0),
        "golden_trajectory_false_positives": int(
            evaluation.get("golden_trajectory_false_positives") or 0
        ),
        "hold_reasons": [str(item) for item in (evaluation.get("hold_reasons") or ()) if str(item)],
    }


__all__ = [
    "DEFAULT_MAX_FALSE_NEGATIVE_RATE",
    "DEFAULT_MAX_FALSE_POSITIVE_RATE",
    "DEFAULT_MAX_GOLDEN_FP_RATE",
    "SUPPORTED_CANARY_GATE_TYPES",
    "CanaryEvaluator",
    "build_shadow_evaluation_summary",
    "evaluate_candidate_gate_on_fixture",
    "evaluate_gate_ratchet_canaries",
    "validate_gate_ratchet_canary_contract",
]
