"""Deterministic full-run golden trajectory contract loader, trace normalizer, and evaluator."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values, verify_telemetry_redaction
from mprovenAI.harness.validate import load_schema, validate_payload

_STATE_MAP: dict[str, str] = {
    "advanced": "ADVANCED",
    "committed": "ADVANCED",
    "reviewed": "ADVANCED",
    "ready_for_approval": "ADVANCED",
    "ok": "ADVANCED",
    "completed": "ADVANCED",
    "passed": "ADVANCED",
    "halted": "HALTED",
    "exhausted": "HALTED",
    "budget_halted": "HALTED",
    "blocked": "BLOCKED",
    "disagreement_flagged": "BLOCKED",
    "unverified_claims": "BLOCKED",
    "error": "BLOCKED",
    "failed": "BLOCKED",
    "held": "BLOCKED",
}


def norm_path(raw: Any) -> str:
    """Normalize a workspace path string to clean POSIX form."""
    return str(raw or "").strip().replace("\\", "/").lstrip("./")


def clean_str_list(raw: Any, *, normalize_paths: bool = False) -> list[str]:
    """Extract a list of trimmed non-blank strings from ``raw``."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    out: list[str] = []
    for item in raw:
        val = norm_path(item) if normalize_paths else str(item or "").strip()
        if val:
            out.append(val)
    return out


def as_map(value: Any) -> Mapping[str, Any]:
    """Return ``value`` if it is a mapping, else an empty dict."""
    return value if isinstance(value, Mapping) else {}


def _nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return max(0, int(value))


def _nonneg_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return max(0.0, float(value))


def _extract_tool_calls(raw: Mapping[str, Any]) -> list[str]:
    direct = raw.get("tool_calls")
    if isinstance(direct, Sequence) and not isinstance(direct, str | bytes):
        out: list[str] = []
        for item in direct:
            if isinstance(item, Mapping):
                name = str(
                    item.get("tool_id") or item.get("name") or item.get("tool") or ""
                ).strip()
            else:
                name = str(item or "").strip()
            if name:
                out.append(name)
        return out
    receipts = raw.get("tool_receipts") or as_map(raw.get("verification")).get("tool_receipts")
    if isinstance(receipts, Sequence) and not isinstance(receipts, str | bytes):
        return [
            name
            for entry in receipts
            if isinstance(entry, Mapping)
            and (name := str(entry.get("tool_id") or entry.get("tool") or "").strip())
        ]
    return []


def _count_diff_lines(diff_text: str) -> int:
    count = 0
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")):
            count += 1
    return count


def _extract_diff_info(raw: Mapping[str, Any]) -> tuple[list[str], int]:
    diff_map = as_map(raw.get("final_diff"))
    touched = clean_str_list(
        diff_map.get("touched_files") or raw.get("changed_files") or raw.get("touched_files"),
        normalize_paths=True,
    )
    diff_text = str(
        diff_map.get("unified_diff") or raw.get("diff_preview") or raw.get("unified_diff") or ""
    )
    if diff_map.get("changed_lines") is not None:
        changed_lines = _nonneg_int(diff_map.get("changed_lines"))
    elif raw.get("changed_lines") is not None:
        changed_lines = _nonneg_int(raw.get("changed_lines"))
    else:
        changed_lines = _count_diff_lines(diff_text)
    return touched, changed_lines


def _extract_state_transitions(raw: Mapping[str, Any], final_state: str) -> list[str]:
    for key in ("state_transitions", "stages_executed"):
        found = clean_str_list(raw.get(key))
        if found:
            return found
    attempts = raw.get("attempts")
    if isinstance(attempts, Sequence) and not isinstance(attempts, str | bytes):
        steps = [
            str(a.get("verification_status") or "").strip()
            for a in attempts
            if isinstance(a, Mapping) and str(a.get("verification_status") or "").strip()
        ]
        if steps:
            return [*steps, final_state]
    before = str(raw.get("phase_before") or "").strip()
    after = str(raw.get("phase_after") or "").strip()
    if before or after:
        return [p for p in (before, after, final_state) if p]
    return [final_state]


def _normalize_final_state(raw: Mapping[str, Any]) -> str:
    candidate = str(raw.get("final_state") or raw.get("status") or "").strip()
    if not candidate and raw.get("halted"):
        return "HALTED"
    mapped = _STATE_MAP.get(candidate.lower())
    return mapped or (candidate.upper() if candidate else "BLOCKED")


def _extract_budget(raw_trace: Mapping[str, Any]) -> tuple[int, float, int]:
    budget = (
        as_map(raw_trace.get("budget"))
        or as_map(raw_trace.get("budget_guardrails"))
        or as_map(raw_trace.get("metrics"))
    )
    tok = _nonneg_int(
        budget.get("total_tokens")
        if budget.get("total_tokens") is not None
        else (
            budget.get("total_tokens_used")
            if budget.get("total_tokens_used") is not None
            else raw_trace.get("total_tokens")
        )
    )
    if tok == 0 and (raw_trace.get("input_tokens") or raw_trace.get("output_tokens")):
        tok = _nonneg_int(raw_trace.get("input_tokens")) + _nonneg_int(
            raw_trace.get("output_tokens")
        )
    cost = _nonneg_float(
        budget.get("cost_usd")
        if budget.get("cost_usd") is not None
        else (
            budget.get("estimated_cost_usd")
            if budget.get("estimated_cost_usd") is not None
            else raw_trace.get("estimated_cost_usd")
        )
    )
    wall = _nonneg_int(
        budget.get("wall_clock_ms")
        if budget.get("wall_clock_ms") is not None
        else (
            budget.get("elapsed_ms")
            if budget.get("elapsed_ms") is not None
            else (raw_trace.get("wall_clock_ms") or raw_trace.get("latency_ms"))
        )
    )
    return tok, cost, wall


def normalize_run_trace(raw_trace: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a synthetic, recorded, dogfood, or harness trace into canonical form."""
    final_state = _normalize_final_state(raw_trace)
    rc = as_map(raw_trace.get("retrieved_context"))
    paths = clean_str_list(
        rc.get("paths")
        or raw_trace.get("retrieved_paths")
        or raw_trace.get("included_files")
        or raw_trace.get("target_files"),
        normalize_paths=True,
    )
    proj_tokens = _nonneg_int(
        rc.get("projection_tokens")
        if rc.get("projection_tokens") is not None
        else (
            raw_trace.get("projection_tokens")
            if raw_trace.get("projection_tokens") is not None
            else raw_trace.get("input_tokens")
        )
    )
    touched, changed_lines = _extract_diff_info(raw_trace)
    total_tokens, cost_usd, wall_ms = _extract_budget(raw_trace)
    return {
        "tool_calls": _extract_tool_calls(raw_trace),
        "retrieved_paths": paths,
        "projection_tokens": proj_tokens,
        "state_transitions": _extract_state_transitions(raw_trace, final_state),
        "touched_files": touched,
        "changed_lines": changed_lines,
        "total_tokens": total_tokens,
        "cost_usd": cost_usd,
        "wall_clock_ms": wall_ms,
        "final_state": final_state,
        "telemetry_payload": dict(raw_trace),
    }


def _index_trace_sequence(items: Sequence[Any]) -> dict[str, Mapping[str, Any]]:
    indexed: dict[str, Mapping[str, Any]] = {}
    for idx, item in enumerate(items):
        if isinstance(item, Mapping):
            tid = str(item.get("trajectory_id") or item.get("step_name") or f"trace_{idx}").strip()
            if tid:
                indexed[tid] = item
    return indexed


def _parse_mapping_traces(parsed: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    nested = parsed.get("traces")
    if isinstance(nested, Mapping):
        return {
            str(k).strip(): v
            for k, v in nested.items()
            if str(k).strip() and isinstance(v, Mapping)
        }
    if isinstance(nested, list):
        return _index_trace_sequence(nested)
    if tid := str(parsed.get("trajectory_id") or "").strip():
        return {tid: parsed}
    return {
        str(k).strip(): v for k, v in parsed.items() if str(k).strip() and isinstance(v, Mapping)
    }


def load_recorded_traces(path: Path | str) -> dict[str, Mapping[str, Any]]:
    """Load recorded or live trajectory traces from a ``.json`` or ``.jsonl`` file."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"trajectory trace input path not found: {target}")
    raw_text = target.read_text(encoding="utf-8").strip()
    if not raw_text:
        return {}
    if target.suffix.lower() == ".jsonl":
        recs = [
            p
            for ln in raw_text.splitlines()
            if ln.strip() and isinstance(p := json.loads(ln), Mapping)
        ]
        return _index_trace_sequence(recs)
    parsed = json.loads(raw_text)
    if isinstance(parsed, Mapping):
        return _parse_mapping_traces(parsed)
    if isinstance(parsed, list):
        return _index_trace_sequence(parsed)
    raise ValueError(f"expected JSON object or list in trajectory trace file: {target}")


def _record(
    checks: list[dict[str, Any]], check_id: str, category: str, passed: bool, detail: str
) -> None:
    checks.append(
        {"check_id": check_id, "category": category, "passed": bool(passed), "detail": detail}
    )


def _is_subsequence(expected: Sequence[str], actual: Sequence[str]) -> bool:
    idx = 0
    for item in actual:
        if idx < len(expected) and item == expected[idx]:
            idx += 1
    return idx == len(expected)


def _check_int_range(
    checks: list[dict[str, Any]],
    *,
    check_id: str,
    category: str,
    actual: int,
    bounds: Mapping[str, Any],
) -> None:
    low = bounds.get("min")
    high = bounds.get("max")
    ok_low = low is None or actual >= int(low)
    ok_high = high is None or actual <= int(high)
    _record(
        checks, check_id, category, ok_low and ok_high, f"observed={actual}, range=[{low}, {high}]"
    )


def _check_set_assertions(  # noqa: PLR0913
    checks: list[dict[str, Any]],
    *,
    category: str,
    observed: set[str],
    required_key: str,
    required_vals: list[str],
    excluded_key: str,
    excluded_vals: list[str],
) -> None:
    if required_vals:
        missing = [item for item in required_vals if item not in observed]
        _record(checks, f"{category}.{required_key}", category, not missing, f"missing={missing}")
    if excluded_vals:
        hits = [item for item in excluded_vals if item in observed]
        _record(checks, f"{category}.{excluded_key}", category, not hits, f"excluded_hits={hits}")


def check_tool_calls(
    spec: Mapping[str, Any], trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Evaluate subsequence, unordered_contains, forbidden, and count_range tool assertions."""
    calls = list(trace["tool_calls"])
    if subseq := clean_str_list(spec.get("subsequence")):
        ok = _is_subsequence(subseq, calls)
        _record(checks, "tool_calls.subsequence", "tool_calls", ok, f"expected={subseq}")
    _check_set_assertions(
        checks,
        category="tool_calls",
        observed=set(calls),
        required_key="unordered_contains",
        required_vals=clean_str_list(spec.get("unordered_contains")),
        excluded_key="forbidden",
        excluded_vals=clean_str_list(spec.get("forbidden")),
    )
    if isinstance(rng := spec.get("count_range"), Mapping):
        _check_int_range(
            checks,
            check_id="tool_calls.count_range",
            category="tool_calls",
            actual=len(calls),
            bounds=rng,
        )


def check_retrieved_context(
    spec: Mapping[str, Any], trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Evaluate must_include_paths, must_not_include_paths, and max_projection_tokens."""
    _check_set_assertions(
        checks,
        category="retrieved_context",
        observed=set(trace["retrieved_paths"]),
        required_key="must_include_paths",
        required_vals=clean_str_list(spec.get("must_include_paths"), normalize_paths=True),
        excluded_key="must_not_include_paths",
        excluded_vals=clean_str_list(spec.get("must_not_include_paths"), normalize_paths=True),
    )
    if (cap := spec.get("max_projection_tokens")) is not None:
        actual = int(trace["projection_tokens"])
        _record(
            checks,
            "retrieved_context.max_projection_tokens",
            "retrieved_context",
            actual <= int(cap),
            f"tokens={actual}, max={int(cap)}",
        )


def check_state_path(pattern: str, trace: Mapping[str, Any], checks: list[dict[str, Any]]) -> None:
    """Match ``pattern`` regex against the arrow-delimited state transition sequence."""
    joined = "->".join(trace["state_transitions"])
    try:
        matched, detail = re.search(pattern, joined) is not None, f"path={joined!r}"
    except re.error as exc:
        matched, detail = False, f"invalid state_path regex: {exc}"
    _record(checks, "state_path", "state_path", matched, detail)


def check_final_diff(
    spec: Mapping[str, Any], trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Evaluate must_touch, must_not_touch, and changed_lines_range diff assertions."""
    _check_set_assertions(
        checks,
        category="final_diff",
        observed=set(trace["touched_files"]),
        required_key="must_touch",
        required_vals=clean_str_list(spec.get("must_touch"), normalize_paths=True),
        excluded_key="must_not_touch",
        excluded_vals=clean_str_list(spec.get("must_not_touch"), normalize_paths=True),
    )
    if isinstance(rng := spec.get("changed_lines_range"), Mapping):
        _check_int_range(
            checks,
            check_id="final_diff.changed_lines_range",
            category="final_diff",
            actual=int(trace["changed_lines"]),
            bounds=rng,
        )


def check_redaction_and_budget(
    assertions: Mapping[str, Any], trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Verify zero secret/PII hits in telemetry and numeric token/cost/wall-clock ceilings."""
    red_spec = as_map(assertions.get("telemetry_redaction"))
    req_sec = bool(red_spec.get("require_zero_secrets", True))
    req_pii = bool(red_spec.get("require_zero_pii", True))
    if req_sec or req_pii:
        hits = verify_telemetry_redaction(trace["telemetry_payload"], check_pii=req_pii)
        if not req_sec:
            hits = [h for h in hits if "pii" in h.lower()]
        _record(checks, "telemetry_redaction", "telemetry_redaction", not hits, f"hits={len(hits)}")
    bounds = as_map(assertions.get("budget_bounds"))
    for key, trace_key in (
        ("max_tokens", "total_tokens"),
        ("max_cost_usd", "cost_usd"),
        ("max_wall_clock_ms", "wall_clock_ms"),
    ):
        if (limit := bounds.get(key)) is not None:
            actual = float(trace[trace_key])
            ok = actual <= float(limit)
            _record(checks, f"budget_bounds.{key}", "budget_bounds", ok, f"{actual} <= {limit}")


def check_final_state(
    expected_state: str, trace: Mapping[str, Any], checks: list[dict[str, Any]]
) -> None:
    """Verify final_state matches ADVANCED, HALTED, or BLOCKED."""
    actual = str(trace["final_state"])
    _record(
        checks,
        "final_state",
        "final_state",
        actual == expected_state,
        f"expected={expected_state}, observed={actual}",
    )


DEFAULT_GOLDEN_TRAJECTORIES_PATH = Path("catalogs/golden_trajectories.json")

DEFAULT_GOLDEN_TRAJECTORY_SCHEMA = Path("catalogs/schemas/golden_trajectory.json")


def load_golden_trajectories(
    path: Path = DEFAULT_GOLDEN_TRAJECTORIES_PATH,
    schema_path: Path = DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
) -> dict[str, Any]:
    """Load and strictly validate ``catalogs/golden_trajectories.json``."""
    loaded, err = load_catalog_payload(path)
    if err is not None or not isinstance(loaded, Mapping):
        raise ValueError(err or f"expected golden trajectories catalog at {path}")
    schema = load_schema(schema_path)
    errors = validate_payload(dict(loaded), schema)
    if errors:
        raise ValueError("; ".join(errors))
    seen: set[str] = set()
    entries = list(loaded["trajectories"])
    for item in entries:
        tid = str(item["trajectory_id"]).strip()
        if tid in seen:
            raise ValueError(f"duplicate trajectory_id {tid!r}")
        seen.add(tid)
    return {
        "schema_version": str(loaded.get("schema_version") or "0.1.0"),
        "schema_maturity": str(loaded.get("schema_maturity") or "provisional"),
        "trajectories": entries,
    }


def evaluate_golden_trajectory(
    spec: Mapping[str, Any],
    raw_trace: Mapping[str, Any],
) -> dict[str, Any]:
    """Evaluate one recorded, synthetic, or live run trace against a golden trajectory contract."""
    assertions = spec.get("assertions")
    if not isinstance(assertions, Mapping):
        raise ValueError(f"golden trajectory {spec.get('trajectory_id')!r} missing assertions")
    trace = normalize_run_trace(raw_trace)
    checks: list[dict[str, Any]] = []
    if isinstance(tc := assertions.get("tool_calls"), Mapping):
        check_tool_calls(tc, trace, checks)
    if isinstance(rc := assertions.get("retrieved_context"), Mapping):
        check_retrieved_context(rc, trace, checks)
    if isinstance(sp := assertions.get("state_path"), str) and sp.strip():
        check_state_path(sp, trace, checks)
    if isinstance(fd := assertions.get("final_diff"), Mapping):
        check_final_diff(fd, trace, checks)
    check_redaction_and_budget(assertions, trace, checks)
    check_final_state(str(assertions["final_state"]), trace, checks)
    failed = [c["check_id"] for c in checks if not c["passed"]]
    result: dict[str, Any] = {
        "trajectory_id": str(spec["trajectory_id"]),
        "title": str(spec.get("title") or spec["trajectory_id"]),
        "domain": str(spec.get("domain") or "general"),
        "split": str(spec.get("split") or "dev"),
        "passed": bool(checks) and not failed,
        "failed_assertions": failed,
        "checks": checks,
        "observed": {
            "tool_calls": trace["tool_calls"],
            "retrieved_paths": trace["retrieved_paths"],
            "projection_tokens": trace["projection_tokens"],
            "state_path": "->".join(trace["state_transitions"]),
            "touched_files": trace["touched_files"],
            "changed_lines": trace["changed_lines"],
            "total_tokens": trace["total_tokens"],
            "cost_usd": trace["cost_usd"],
            "wall_clock_ms": trace["wall_clock_ms"],
            "final_state": trace["final_state"],
        },
    }
    return dict(redact_payload_values(result, redact_pii=True))


def _filter_specs(
    catalog: Mapping[str, Any],
    *,
    trajectory_ids: Sequence[str],
    split: str,
) -> list[Mapping[str, Any]]:
    wanted_ids = {str(item).strip() for item in trajectory_ids if str(item).strip()}
    wanted_split = (split or "all").strip().lower()
    selected: list[Mapping[str, Any]] = []
    for item in catalog.get("trajectories") or ():
        if not isinstance(item, Mapping):
            continue
        tid = str(item.get("trajectory_id") or "").strip()
        if wanted_ids and tid not in wanted_ids:
            continue
        item_split = str(item.get("split") or "dev").strip().lower()
        if wanted_split not in {"", "all", item_split}:
            continue
        selected.append(item)
    return selected


def _missing_trace_result(spec: Mapping[str, Any]) -> dict[str, Any]:
    msg = "Supplied trace input lacked a record for this trajectory_id."
    return {
        "trajectory_id": str(spec["trajectory_id"]),
        "title": str(spec.get("title") or spec["trajectory_id"]),
        "domain": str(spec.get("domain") or "general"),
        "split": str(spec.get("split") or "dev"),
        "passed": False,
        "failed_assertions": ["trace_missing"],
        "checks": [
            {"check_id": "trace_missing", "category": "trace_input", "passed": False, "detail": msg}
        ],
        "observed": {},
    }


def _aggregate_domain_stats(results: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    by_domain: dict[str, dict[str, Any]] = {}
    for row in results:
        dom = str(row["domain"])
        bucket = by_domain.setdefault(dom, {"total": 0, "passed": 0})
        bucket["total"] += 1
        bucket["passed"] += int(bool(row["passed"]))
    for bucket in by_domain.values():
        bucket["pass_rate"] = (
            round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else 0.0
        )
    return by_domain


def _suite_recommendations(results: Sequence[Mapping[str, Any]], passed_count: int) -> list[str]:
    total = len(results)
    if passed_count == total:
        return [
            f"[GOLDEN_TRAJECTORY_PASS] All {total} golden trajectory contracts "
            "passed deterministically."
        ]
    return [
        f"[TRAJECTORY_REGRESSION] {r['trajectory_id']}: failed {', '.join(r['failed_assertions'])}."
        for r in results
        if not r["passed"]
    ]


def _evaluate_spec_with_source(
    spec: Mapping[str, Any], traces_by_id: Mapping[str, Mapping[str, Any]] | None
) -> dict[str, Any]:
    tid = str(spec["trajectory_id"])
    trace = (
        traces_by_id.get(tid) if isinstance(traces_by_id, Mapping) else spec.get("reference_trace")
    )
    if isinstance(trace, Mapping):
        return evaluate_golden_trajectory(spec, trace)
    return _missing_trace_result(spec)


def evaluate_golden_trajectory_suite(  # noqa: PLR0913
    catalog: Mapping[str, Any] | None = None,
    traces_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    trajectory_ids: Sequence[str] = (),
    split: str = "all",
    catalog_path: Path = DEFAULT_GOLDEN_TRAJECTORIES_PATH,
    schema_path: Path = DEFAULT_GOLDEN_TRAJECTORY_SCHEMA,
) -> dict[str, Any]:
    """Evaluate selected golden trajectory contracts offline against supplied/reference traces."""
    started = time.monotonic()
    loaded = (
        catalog
        if isinstance(catalog, Mapping)
        else load_golden_trajectories(catalog_path, schema_path)
    )
    specs = _filter_specs(loaded, trajectory_ids=trajectory_ids, split=split)
    if not specs:
        raise ValueError(f"golden trajectory selection ({split}) matched zero trajectories")
    results = [_evaluate_spec_with_source(spec, traces_by_id) for spec in specs]
    passed_count = sum(1 for r in results if r["passed"])
    total = len(results)
    report: dict[str, Any] = {
        "status": "ok" if passed_count == total else "failed",
        "mode": "golden_trajectories",
        "split": split,
        "trace_source": "supplied" if isinstance(traces_by_id, Mapping) else "catalog_reference",
        "elapsed_ms": max(0, int((time.monotonic() - started) * 1000)),
        "total_trajectories": total,
        "passed_trajectories": passed_count,
        "pass_rate": round(passed_count / total, 4) if total else 0.0,
        "by_domain": _aggregate_domain_stats(results),
        "results": results,
        "recommendations": _suite_recommendations(results, passed_count),
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def format_golden_trajectory_report(report: Mapping[str, Any]) -> str:
    """Render one compact, redacted plain-English summary card for golden trajectory evaluation."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    total = int(redacted.get("total_trajectories") or 0)
    passed = int(redacted.get("passed_trajectories") or 0)
    rate = float(redacted.get("pass_rate") or 0.0)
    src = redacted.get("trace_source", "catalog_reference")
    split = redacted.get("split", "all")
    lines = [
        "=== mprovenAI Golden Trajectory Evaluation ===",
        f"Status: {redacted.get('status', 'unknown')} | Passed: {passed}/{total} ({rate:.0%}) "
        f"| Source: {src} | Split: {split}",
    ]
    for row in redacted.get("results") or ():
        if not isinstance(row, Mapping):
            continue
        state = "PASS" if row.get("passed") else "FAIL"
        failed = row.get("failed_assertions") or ()
        suffix = f" (failed: {', '.join(str(x) for x in failed)})" if failed else ""
        raw_obs = row.get("observed")
        obs: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
        lines.append(
            f"- [{state}] {row.get('trajectory_id')} [{row.get('domain')}/{row.get('split')}] "
            f"state={obs.get('final_state', '-')}{suffix}"
        )
    lines.append(f"Elapsed: {int(redacted.get('elapsed_ms') or 0)}ms | Catalogs mutated: False")
    lines.append("Run with --json for full redacted assertion breakdown.")
    return "\n".join(lines)


def add_golden_trajectory_args(parser: Any) -> None:
    """Register golden trajectory evaluation flags on an ``eval_sweep`` CLI parser."""
    parser.add_argument(
        "--golden-trajectories",
        action="store_true",
        help="Evaluate full-run golden trajectory assertions offline against traces.",
    )
    parser.add_argument(
        "--trajectory-input",
        default=None,
        help="Optional .json or .jsonl path of recorded/live run traces to grade.",
    )
    parser.add_argument(
        "--trajectory-id",
        action="append",
        default=[],
        help="Filter golden trajectory evaluation to specific trajectory_id(s) (repeatable).",
    )


def run_golden_trajectory_cli(args: Any) -> tuple[dict[str, Any], int]:
    """Execute ``--golden-trajectories`` CLI flow and return ``(report, exit_code)``."""
    traces = load_recorded_traces(args.trajectory_input) if args.trajectory_input else None
    wanted_ids = list(getattr(args, "trajectory_id", ()) or ())
    split_val = "all" if wanted_ids else str(getattr(args, "split", "all") or "all")
    report = evaluate_golden_trajectory_suite(
        traces_by_id=traces,
        trajectory_ids=wanted_ids,
        split=split_val,
    )
    return report, 0 if report.get("status") == "ok" else 1


def handle_golden_trajectory_cli(args: Any) -> int:
    """Execute ``--golden-trajectories`` CLI flow, print JSON or summary card, and return code."""
    report, exit_code = run_golden_trajectory_cli(args)
    if getattr(args, "json_output", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_golden_trajectory_report(report))
    return exit_code


__all__ = [
    "DEFAULT_GOLDEN_TRAJECTORIES_PATH",
    "DEFAULT_GOLDEN_TRAJECTORY_SCHEMA",
    "add_golden_trajectory_args",
    "as_map",
    "check_final_diff",
    "check_final_state",
    "check_redaction_and_budget",
    "check_retrieved_context",
    "check_state_path",
    "check_tool_calls",
    "clean_str_list",
    "evaluate_golden_trajectory",
    "evaluate_golden_trajectory_suite",
    "format_golden_trajectory_report",
    "handle_golden_trajectory_cli",
    "load_golden_trajectories",
    "load_recorded_traces",
    "norm_path",
    "normalize_run_trace",
    "run_golden_trajectory_cli",
]
