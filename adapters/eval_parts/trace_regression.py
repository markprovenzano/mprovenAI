"""JSONL trace-to-regression extractor, staged writer, and eval_sweep CLI helpers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.model_check_parts.reports import _ensure_safe_output_path
from mprovenAI.harness.runtime_policy import redact_payload_values

from .benchmarks import (
    DEFAULT_EVAL_BENCHMARKS_PATH,
    DEFAULT_EVAL_BENCHMARKS_SCHEMA,
    load_eval_benchmarks,
)
from .trace_regression_cases import (
    DEFAULT_SUITE_IDS,
    convert_failing_trace_to_regression_case,
    is_failing_trajectory,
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


__all__ = [
    "DEFAULT_SUITE_IDS",
    "add_trace_regression_args",
    "convert_failing_trace_to_regression_case",
    "extract_regression_cases_from_jsonl",
    "format_trace_regression_summary",
    "handle_trace_regression_cli",
    "is_failing_trajectory",
]
