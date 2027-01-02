"""JSONL trace-to-regression extractor, staged writer, and eval_sweep CLI helpers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.model_check_parts.reports import _ensure_safe_output_path
from adapters.model_check_parts.verdict import validate_audit_verdict
from mprovenAI.harness.runtime_policy import redact_payload_values

from .benchmarks import (
    DEFAULT_EVAL_BENCHMARKS_PATH,
    DEFAULT_EVAL_BENCHMARKS_SCHEMA,
    load_eval_benchmarks,
)
from .infra_fault_constants import (
    AUTH_FAILURE_REASONS,
    BILLING_FAILURE_REASONS,
    TIMEOUT_FAILURE_REASONS,
    TRANSIENT_UPSTREAM_5XX_REASONS,
    UNREACHABLE_FAILURE_REASONS,
)
from .trace_regression_cases import (
    DEFAULT_SUITE_IDS,
    convert_failing_trace_to_regression_case,
    is_failing_trajectory,
)

CHECKER_INFRA_IDS = (
    frozenset(
        {
            "model_unavailable",
            "rate_limit_exceeded",
            "secret_unavailable",
            "checker_unavailable",
            "distinct_model_family_violation",
        }
    )
    | UNREACHABLE_FAILURE_REASONS
    | TIMEOUT_FAILURE_REASONS
    | TRANSIENT_UPSTREAM_5XX_REASONS
    | AUTH_FAILURE_REASONS
    | BILLING_FAILURE_REASONS
)


def _write_staged_regressions(
    payload: Mapping[str, Any], output_path: Path | str, *, catalogs_dir: Path | None = None
) -> str:
    target = _ensure_safe_output_path(output_path, catalogs_dir=catalogs_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    return str(target)


def _read_jsonl_records(source: Path) -> tuple[list[Mapping[str, Any]], int]:
    records: list[Mapping[str, Any]] = []
    malformed = 0
    for raw in source.read_text(encoding="utf-8").splitlines():
        if not (line := raw.strip()):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if isinstance(parsed, Mapping):
            records.append(parsed)
        else:
            malformed += 1
    return records, malformed


def extract_regression_cases_from_jsonl(  # noqa: PLR0913
    log_path: Path | str,
    *,
    benchmarks_catalog_path: Path = DEFAULT_EVAL_BENCHMARKS_PATH,
    schema_path: Path = DEFAULT_EVAL_BENCHMARKS_SCHEMA,
    output_path: Path | str | None = None,
    catalogs_dir: Path | None = None,
    max_cases: int = 20,
) -> dict[str, Any]:
    """Read failing trajectories from JSONL and stage redacted planned regression cases."""
    source = Path(log_path)
    if not source.is_file():
        raise FileNotFoundError(f"trajectory log path not found: {source}")
    catalog = load_eval_benchmarks(benchmarks_catalog_path, schema_path)
    suite_ids = [str(s["suite_id"]) for s in catalog["suites"]]
    known_ids = {str(c["case_id"]) for c in catalog["cases"]}
    records, malformed = _read_jsonl_records(source)
    failing_records = [rec for rec in records if is_failing_trajectory(rec)]
    generated: list[dict[str, Any]] = []
    cap = max(1, int(max_cases))
    for rec in failing_records[:cap]:
        case = convert_failing_trace_to_regression_case(
            rec, existing_case_ids=known_ids, suite_ids=suite_ids, schema_path=schema_path
        )
        if case is not None:
            known_ids.add(str(case["case_id"]))
            generated.append(case)
    written = (
        _write_staged_regressions(
            {"status": "planned", "cases": generated, "catalogs_mutated": False},
            output_path,
            catalogs_dir=catalogs_dir,
        )
        if output_path is not None
        else None
    )
    report: dict[str, Any] = {
        "status": "ok",
        "mode": "trace_regression_extract",
        "source_log_path": str(source),
        "scanned_traces": len(records),
        "failing_traces": len(failing_records),
        "malformed_lines": malformed,
        "generated_count": len(generated),
        "cases": generated,
        "output_path": written,
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def format_trace_regression_summary(report: Mapping[str, Any]) -> str:
    """Render a compact plain-English summary card for staged trace regression extraction."""
    lines = [
        "=== mprovenAI Trace-to-Regression Extraction ===",
        f"Scanned: {int(report.get('scanned_traces') or 0)} | "
        f"Failing: {int(report.get('failing_traces') or 0)} | "
        f"Planned cases generated: {int(report.get('generated_count') or 0)}",
    ]
    for case in report.get("cases") or ():
        if isinstance(case, Mapping):
            lines.append(f"- [planned] {case.get('case_id')} -> suite={case.get('suite_id')}")
    if out := str(report.get("output_path") or "").strip():
        lines.append(f"Staged output: {out}")
    lines.append("Catalogs mutated: False")
    return "\n".join(lines)


def add_trace_regression_args(parser: Any) -> None:
    """Register trace-to-regression CLI options on an ``eval_sweep`` parser."""
    parser.add_argument(
        "--extract-regressions",
        default=None,
        help="Read failing trajectories from JSONL and generate planned redacted regression cases.",
    )
    parser.add_argument(
        "--regressions-out",
        default=None,
        help="Optional staged JSON output path outside catalogs/ for extracted regression cases.",
    )


def handle_trace_regression_cli(args: Any, *, catalogs_dir: Path | None = None) -> int:
    """Execute ``--extract-regressions`` CLI flow and print JSON or summary card."""
    report = extract_regression_cases_from_jsonl(
        args.extract_regressions,
        output_path=getattr(args, "regressions_out", None),
        catalogs_dir=catalogs_dir,
    )
    if getattr(args, "json_output", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_trace_regression_summary(report))
    return 0


def _strip_checker_prefix(fid: str) -> str:
    return fid[8:] if fid.startswith("checker:") else fid


def gates_only_diversity_block(gates: Mapping[str, Any]) -> bool:
    """Return True when deterministic gates passed or only blocked checker pairing diversity."""
    if not gates or bool(gates.get("passed", True)):
        return True
    hits = gates.get("hits")
    if isinstance(hits, list) and hits:
        return all(
            isinstance(h, Mapping) and str(h.get("gate_id") or "") == "distinct_model_family_gate"
            for h in hits
        )
    fids = [str(f).strip() for f in (gates.get("failure_ids") or ()) if str(f).strip()]
    return bool(fids) and all(f == "distinct_model_family_violation" for f in fids)


def _is_legacy_checker_only_trace(
    record: Mapping[str, Any],
    ce: Mapping[str, Any],
    fids: list[str],
    checker_infra_ids: frozenset[str],
) -> bool:
    raw_out = record.get("output_tokens")
    out_tok = (
        int(raw_out) if isinstance(raw_out, int | float) and not isinstance(raw_out, bool) else 0
    )
    d_lat = int(ce.get("drafter_latency_ms") or record.get("latency_ms") or 0)
    c_lat = ce.get("checker_latency_ms")
    c_zero = isinstance(c_lat, int | float) and not isinstance(c_lat, bool) and c_lat == 0
    gate_hits = [str(g).strip() for g in (ce.get("gate_hits") or ()) if str(g).strip()]
    gates_ok = bool(ce.get("gate_passed", False)) or (
        bool(gate_hits) and all(g == "distinct_model_family_gate" for g in gate_hits)
    )
    only_ch = not fids or all(_strip_checker_prefix(f) in checker_infra_ids for f in fids)
    return out_tok > 0 and d_lat > 0 and c_zero and gates_ok and only_ch


def checker_fault_from_trajectory(
    record: Mapping[str, Any],
    ce: Mapping[str, Any],
    fids: list[str],
    ok_run: bool,
    *,
    checker_infra_ids: frozenset[str],
) -> tuple[bool, list[str]]:
    """Detect checker-only faults on new and legacy RL trajectory rows."""
    if ok_run:
        return False, []
    explicit_cfids = [
        str(f).strip() for f in (record.get("checker_failure_ids") or ()) if str(f).strip()
    ]
    scoped_cfids = [_strip_checker_prefix(f) for f in fids if f.startswith("checker:")]
    role = str(record.get("fault_role") or record.get("fault_owner") or "").strip().lower()
    if (
        role == "checker"
        or bool(record.get("checker_infra"))
        or bool(explicit_cfids)
        or "checker_unavailable" in fids
        or bool(scoped_cfids)
    ):
        cfids = list(dict.fromkeys([*explicit_cfids, *scoped_cfids])) or ["checker_unavailable"]
        return True, cfids
    if _is_legacy_checker_only_trace(record, ce, fids, checker_infra_ids):
        return True, (list(dict.fromkeys(fids)) or ["checker_unavailable"])
    return False, []


VARIANT_STEP_PREFIX = "eval_variant_"


def variant_step_name(step_name: str) -> str:
    """Prefix a sweep step so variant trajectories stay distinct from the base slot."""
    clean = step_name.strip() or "trajectory_step"
    return clean if clean.startswith(VARIANT_STEP_PREFIX) else f"{VARIANT_STEP_PREFIX}{clean}"


def isolate_variant_slot(
    slot_id: str, step_name: str, upstream_model: str | None = None, *, is_variant: bool = False
) -> str:
    """Format variant-scoped slot label when ``step_name`` or ``is_variant`` marks a variant."""
    clean_slot = slot_id.strip()
    if not clean_slot or ("[" in clean_slot and clean_slot.endswith("]")):
        return clean_slot
    if not (is_variant or step_name.startswith(VARIANT_STEP_PREFIX)):
        return clean_slot
    clean_up = upstream_model.strip() if isinstance(upstream_model, str) else ""
    return f"{clean_slot}[{clean_up}]" if clean_up else f"{clean_slot}[eval_variant]"


def verdict_is_valid(report: Mapping[str, Any], checker: Mapping[str, Any]) -> bool:
    """Return True when the canary or checker AuditVerdict payload validates cleanly."""
    if report.get("deterministic_canary_graded"):
        return (
            bool(report["canary_verdict_valid"])
            if "canary_verdict_valid" in report
            else not validate_audit_verdict(report.get("normalized_audit_verdict"))
        )
    return checker.get("status") == "ok" and not validate_audit_verdict(checker.get("parsed_json"))


def checker_infra_active(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any],
    gates: Mapping[str, Any],
    *,
    part_failure_id_fn: Any,
) -> str | None:
    """Return the checker-fault reason when drafter succeeded and only checker failed."""
    if drafter.get("status") != "ok" or not gates_only_diversity_block(gates):
        return None
    if not checker:
        return "checker_unavailable" if gates and not bool(gates.get("passed", True)) else None
    fid = part_failure_id_fn(checker)
    if fid in CHECKER_INFRA_IDS:
        return str(fid)
    c_lat = checker.get("latency_ms")
    if checker.get("status") != "ok" and (
        not isinstance(c_lat, int | float) or isinstance(c_lat, bool) or c_lat <= 0
    ):
        return str(fid or "checker_unavailable")
    return None


def report_has_failure(
    report: Mapping[str, Any], target_fid: str, *, part_failure_id_fn: Any
) -> bool:
    """Return True when drafter, checker, or trajectory records ``target_fid``."""
    parts = (report.get("drafter"), report.get("mismatch_checker"))
    if any(part_failure_id_fn(p) == target_fid for p in parts):
        return True
    raw_traj = report.get("rl_trajectory_record")
    fids = raw_traj.get("failure_ids") if isinstance(raw_traj, Mapping) else None
    return isinstance(fids, list) and target_fid in fids


__all__ = [
    "BILLING_FAILURE_REASONS",
    "CHECKER_INFRA_IDS",
    "DEFAULT_SUITE_IDS",
    "VARIANT_STEP_PREFIX",
    "add_trace_regression_args",
    "checker_fault_from_trajectory",
    "checker_infra_active",
    "convert_failing_trace_to_regression_case",
    "extract_regression_cases_from_jsonl",
    "format_trace_regression_summary",
    "gates_only_diversity_block",
    "handle_trace_regression_cli",
    "is_failing_trajectory",
    "isolate_variant_slot",
    "report_has_failure",
    "variant_step_name",
    "verdict_is_valid",
]
