"""Golden benchmark summary, baseline persistence, and regression comparison."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.scoring.pareto import declared_viability_floor
from adapters.eval_parts.scoring.version_provenance import (
    build_baseline_version_fingerprint,
    detect_version_drift,
)
from adapters.model_check_parts.reports import _ensure_safe_output_path
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_BASELINE_DIR = Path("ledger/eval_baselines")

BASELINE_DIR_ENV = "MPROVEN_EVAL_BASELINE_DIR"

_SAFE_ID = re.compile(r"[^a-z0-9_-]+")


def resolve_baseline_dir(explicit: Path | None = None) -> Path:
    """Return the baseline directory, isolating unit tests from the live ledger tree."""
    if explicit is not None:
        return explicit
    override = os.environ.get(BASELINE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    if "unittest" in sys.modules:
        return Path(tempfile.gettempdir()) / f"mproven-eval-baselines.{os.getpid()}"
    return DEFAULT_BASELINE_DIR


def _safe_token(raw: str | None, default: str) -> str:
    return _SAFE_ID.sub("-", str(raw or "").strip().lower()).strip("-") or default


def baseline_file(
    suite_id: str,
    directory: Path | None = None,
    *,
    scope: str | None = None,
) -> Path:
    """Return the scope-isolated redacted baseline path under ``ledger/eval_baselines/``."""
    root = directory or resolve_baseline_dir()
    suite_tok = _safe_token(suite_id, "all")
    scope_tok = _safe_token(scope, "all") if scope is not None else None
    if suite_tok == "all":
        return root / f"{scope_tok or 'all'}.json"
    if scope_tok and scope_tok != "all":
        return root / f"{suite_tok}_{scope_tok}.json"
    return root / f"{suite_tok}.json"


def _case_rows(summary: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = summary.get("case_results")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    rows: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        rows.append(
            {
                "case_id": str(item.get("case_id") or ""),
                "slot_id": str(item.get("slot_id") or ""),
                "passed": bool(item.get("passed")),
                "latency_ms": int(item.get("latency_ms") or 0),
            }
        )
    return rows


def redact_baseline(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Return a secret-and-PII-redacted baseline document with version provenance."""
    payload: dict[str, Any] = {
        "version": 1,
        "suite_id": str(summary.get("suite_id") or "all"),
        "scope": _safe_token(str(summary.get("scope") or "all"), "all"),
        "pass_rate": float(summary.get("pass_rate") or 0),
        "median_latency_ms": float(summary.get("median_latency_ms") or 0),
        "latency_regression_ratio": float(summary.get("latency_regression_ratio") or 1.25),
        "case_results": _case_rows(summary),
    }
    if summary.get("held_out_pass_rate") is not None:
        payload["held_out_pass_rate"] = float(summary["held_out_pass_rate"])
    for key in (
        "disagreement_rate",
        "held_out_disagreement_rate",
        "rolling_held_out_pass_rate",
        "rolling_held_out_disagreement_rate",
    ):
        if summary.get(key) is not None:
            payload[key] = float(summary[key])
    for key in ("rolling_held_out_pass_rates", "rolling_held_out_disagreement_rates"):
        raw = summary.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
            payload[key] = [float(item) for item in raw]
    if isinstance(summary.get("version_provenance"), Mapping):
        payload["version_provenance"] = dict(summary["version_provenance"])
    notes = str(summary.get("notes") or "").strip()
    if notes:
        payload["notes"] = notes
    return dict(redact_payload_values(payload, redact_pii=True))


def save_eval_baseline(summary: Mapping[str, Any], path: Path | str) -> Path:
    """Atomically write a redacted baseline outside ``catalogs/``."""
    target = _ensure_safe_output_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(redact_baseline(summary), indent=2, sort_keys=True) + "\n"
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, target)
    return target


def load_eval_baseline(path: Path | str) -> dict[str, Any] | None:
    """Load a baseline document, returning None when the file is absent or unreadable."""
    target = Path(path)
    if not target.is_file():
        return None
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return dict(parsed) if isinstance(parsed, dict) else None


def _case_key(item: Mapping[str, Any]) -> str:
    return f"{item.get('case_id')}|{item.get('slot_id') or ''}"


def _case_regressions(current: Mapping[str, Any], baseline: Mapping[str, Any]) -> list[str]:
    previous: dict[str, bool] = {}
    for item in _case_rows(baseline):
        previous[_case_key(item)] = bool(item.get("passed"))
    found: list[str] = []
    for item in _case_rows(current):
        if previous.get(_case_key(item)) is True and not bool(item.get("passed")):
            found.append(f"case {item.get('case_id')} is below its saved baseline pass")
    return found


def _scopes_incompatible(current: Mapping[str, Any], baseline: Mapping[str, Any]) -> str | None:
    cur_scope = str(current.get("scope") or "").strip().lower()
    base_scope = str(baseline.get("scope") or "").strip().lower()
    if cur_scope and base_scope and cur_scope != base_scope:
        return (
            f"Baseline scope {base_scope!r} differs from current scope {cur_scope!r}; "
            f"save a dedicated {cur_scope!r} baseline for isolated comparison."
        )
    return None


def compare_eval_baseline(
    current: Mapping[str, Any], baseline: Mapping[str, Any]
) -> dict[str, Any]:
    """Flag pass-rate, scope-isolated latency, and per-case regressions against a saved baseline."""
    if scope_note := _scopes_incompatible(current, baseline):
        return {
            "baseline_status": "scope_mismatch",
            "regressions": [],
            "scope_mismatch_note": scope_note,
            "version_drift": detect_version_drift(current, baseline),
        }
    regressions: list[str] = []
    current_rate = float(current.get("pass_rate") or 0)
    base_rate = float(baseline.get("pass_rate") or 0)
    if current_rate < base_rate:
        regressions.append(
            f"pass rate {current_rate:.0%} is below the saved baseline {base_rate:.0%}"
        )
    cur_ho = current.get("held_out_pass_rate")
    base_ho = baseline.get("held_out_pass_rate")
    if isinstance(cur_ho, int | float) and isinstance(base_ho, int | float) and cur_ho < base_ho:
        regressions.append(
            f"held_out pass rate {float(cur_ho):.0%} is below the saved baseline "
            f"{float(base_ho):.0%}"
        )
    ratio = float(
        current.get("latency_regression_ratio") or baseline.get("latency_regression_ratio") or 1.25
    )
    current_latency = float(current.get("median_latency_ms") or 0)
    base_latency = float(baseline.get("median_latency_ms") or 0)
    if base_latency > 0 and current_latency > base_latency * ratio:
        regressions.append(
            f"median latency {current_latency:.0f}ms exceeds the saved baseline "
            f"{base_latency:.0f}ms by more than the catalog ratio {ratio:.2f}"
        )
    regressions.extend(_case_regressions(current, baseline))
    return {
        "baseline_status": "regressed" if regressions else "matched",
        "regressions": regressions,
        "version_drift": detect_version_drift(current, baseline),
    }


def _disagreement_rate(runs: Sequence[Mapping[str, Any]], *, split: str | None = None) -> float:
    graded = [
        run
        for run in runs
        if not run.get("checker_infra")
        and (split is None or str(run.get("split") or "dev") == split)
    ]
    if not graded:
        return 0.0
    disagreed = sum(
        int(str(run.get("agreement_status") or "") in {"disagreement_flagged", "blocked"})
        for run in graded
    )
    return round(disagreed / len(graded), 4)


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (float(ordered[mid - 1]) + float(ordered[mid])) / 2.0


def _column(runs: Sequence[Mapping[str, Any]], key: str, default: float) -> list[float]:
    return [float(run.get(key) or default) for run in runs]


def _suite_label(graded: Sequence[Mapping[str, Any]]) -> str:
    label = ""
    for run in graded:
        current = str(run.get("suite_id") or "all")
        if label and label != current:
            return "all"
        label = current
    return label or "all"


def _graded_case_rows(graded: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "case_id": str(run.get("case_id") or ""),
            "slot_id": str(run.get("slot_id") or ""),
            "passed": bool(run.get("benchmark_passed")),
            "latency_ms": int(run.get("latency_ms") or 0),
            "failed_checks": list(run.get("failed_checks") or []),
        }
        for run in graded
    ]


def _split_pass_stats(
    graded: Sequence[Mapping[str, Any]], split_name: str
) -> tuple[int, int, float | None]:
    subset = [run for run in graded if str(run.get("split") or "dev") == split_name]
    if not subset:
        return 0, 0, None
    passed_count = sum(1 for run in subset if run.get("benchmark_passed"))
    return len(subset), passed_count, round(passed_count / len(subset), 4)


def build_benchmark_summary(
    runs: Sequence[Mapping[str, Any]],
    *,
    scope: str = "all",
    cases: Sequence[Mapping[str, Any]] = (),
    dataset_revision: str | None = None,
) -> dict[str, Any] | None:
    """Summarize established graded benchmark runs with scope and version provenance."""
    graded: list[Mapping[str, Any]] = []
    excluded_exploration = 0
    passed = 0
    for run in runs:
        if "benchmark_passed" not in run:
            continue
        if bool(run.get("is_exploration_variant")) or isinstance(run.get("canary_grade"), Mapping):
            if bool(run.get("is_exploration_variant")):
                excluded_exploration += 1
            continue
        graded.append(run)
        if run.get("benchmark_passed"):
            passed += 1
    if not graded:
        return None
    ratios = _column(graded, "latency_regression_ratio", 1.25)
    floors = _column(graded, "pass_rate_floor", 0.0)
    dev_total, dev_passed, dev_rate = _split_pass_stats(graded, "dev")
    ho_total, ho_passed, ho_rate = _split_pass_stats(graded, "held_out")
    clean_scope = _safe_token(scope, "all")
    summary: dict[str, Any] = {
        "suite_id": _suite_label(graded),
        "scope": clean_scope,
        "pass_rate": passed / len(graded),
        "passed_runs": passed,
        "total_runs": len(graded),
        "excluded_exploration_runs": excluded_exploration,
        "dev_runs": dev_total,
        "dev_passed_runs": dev_passed,
        "dev_pass_rate": dev_rate,
        "held_out_runs": ho_total,
        "held_out_passed_runs": ho_passed,
        "held_out_pass_rate": ho_rate,
        "median_latency_ms": _median(_column(graded, "latency_ms", 0.0)),
        "latency_regression_ratio": min(ratios) if ratios else 1.25,
        "pass_rate_floor": max(floors) if floors else 0.0,
        "case_results": _graded_case_rows(graded),
        "version_provenance": build_baseline_version_fingerprint(
            runs=graded,
            cases=cases,
            scope=clean_scope,
            dataset_revision=dataset_revision,
        ),
        "baseline_status": "absent",
        "regressions": [],
    }
    declared = declared_viability_floor(graded)
    if declared is not None:
        summary["pareto_viability_floor"] = declared
    _attach_disagreement_rates(summary, graded)
    return summary


def _attach_disagreement_rates(
    summary: dict[str, Any], graded: Sequence[Mapping[str, Any]]
) -> None:
    """Attach overall and held-out disagreement rates used by silent-drift checks."""
    summary["disagreement_rate"] = _disagreement_rate(graded)
    if any(str(run.get("split") or "") == "held_out" for run in graded):
        summary["held_out_disagreement_rate"] = _disagreement_rate(graded, split="held_out")


__all__ = [
    "BASELINE_DIR_ENV",
    "DEFAULT_BASELINE_DIR",
    "baseline_file",
    "build_benchmark_summary",
    "compare_eval_baseline",
    "load_eval_baseline",
    "redact_baseline",
    "resolve_baseline_dir",
    "save_eval_baseline",
]
