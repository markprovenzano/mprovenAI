"""Plain-English CLI runner for ``python -m adapters.ingest``.

Validates source-agnostic candidate catalog batches in safe dry-run mode by
default, displaying accepted/rejected counts, duplicate and near-duplicate
rejections, and moderate overlap warnings as a concise redacted summary card
or full redacted JSON with ``--json``.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.contract_export import (
    format_contract_export_summary,
    write_ingestion_contract,
)
from adapters.ingest_parts.dedup import (
    DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    DEFAULT_SIMILARITY_WARNING_THRESHOLD,
)
from adapters.ingest_parts.pipeline import ingest_candidate_batch
from mprovenAI.harness.runtime_policy import redact_payload_values


def build_ingest_arg_parser() -> argparse.ArgumentParser:
    """Create the argument parser for ``python -m adapters.ingest``."""
    parser = argparse.ArgumentParser(
        prog="python -m adapters.ingest",
        description=(
            "Sanitize, deduplicate, and validate candidate catalog batches from any pluggable "
            "source in safe dry-run mode by default, staging planned entries only with --apply."
        ),
    )
    parser.add_argument(
        "--input",
        default=None,
        metavar="PATH",
        help="Path to the candidate batch JSON file.",
    )
    parser.add_argument(
        "--source",
        default="manual",
        metavar="SOURCE",
        help="Pluggable source identifier (for example notebooklm, gemini, or manual).",
    )
    parser.add_argument(
        "--near-duplicate-threshold",
        type=float,
        default=DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        metavar="FLOAT",
        help=(
            "Deterministic similarity threshold in (0, 1] blocking near-duplicate entries "
            f"(default: {DEFAULT_NEAR_DUPLICATE_THRESHOLD})."
        ),
    )
    parser.add_argument(
        "--warning-threshold",
        type=float,
        default=DEFAULT_SIMILARITY_WARNING_THRESHOLD,
        metavar="FLOAT",
        help=(
            "Deterministic similarity threshold in (0, 1] emitting non-blocking overlap warnings "
            f"(default: {DEFAULT_SIMILARITY_WARNING_THRESHOLD})."
        ),
    )
    parser.add_argument(
        "--workspace",
        default=".",
        metavar="PATH",
        help="Workspace root directory containing catalogs/ (default: current directory).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Persist accepted planned candidates atomically when zero blocking errors exist.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit the full secret/PII-redacted JSON report on stdout.",
    )
    parser.add_argument(
        "--export-contract",
        action="store_true",
        help="Write docs/INGESTION_CONTRACT.md from schemas, ingest specs, and catalog IDs.",
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="PATH",
        help="Optional destination for --export-contract.",
    )
    return parser


def _format_rejected_lines(rejected_entries: Any) -> list[str]:
    """Render concise plain-English bullet lines for rejected batch candidates."""
    if not isinstance(rejected_entries, Sequence) or isinstance(rejected_entries, str | bytes):
        return []
    lines: list[str] = []
    for item in rejected_entries:
        if not isinstance(item, Mapping):
            continue
        etype = str(item.get("entity_type", "entry"))
        eid = str(item.get("entry_id", "<unnamed>"))
        raw_reasons = item.get("reasons", [])
        reasons = (
            "; ".join(str(r).strip() for r in raw_reasons if str(r).strip())
            if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, str | bytes)
            else str(raw_reasons)
        )
        lines.append(f"  - {etype}/{eid}: {reasons or 'Rejected by deterministic checks.'}")
    return lines


def _format_warning_lines(warnings: Any) -> list[str]:
    """Render concise plain-English bullet lines for moderate similarity overlap warnings."""
    if not isinstance(warnings, Sequence) or isinstance(warnings, str | bytes):
        return []
    lines: list[str] = []
    for item in warnings:
        if not isinstance(item, Mapping):
            continue
        cid = str(item.get("candidate_id", "<unnamed>"))
        msg = str(item.get("message", "")).strip()
        if msg:
            lines.append(f"  - {cid}: {msg}")
    return lines


def _str_list(raw: Any) -> list[str]:
    """Return stringified items from a non-string sequence, else an empty list."""
    if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
        return [str(item) for item in raw]
    return []


def _next_steps_line(status: str, dry_run: bool) -> str:
    """Return one plain-English next-steps line for the ingestion summary card."""
    if status == "validated" and dry_run:
        return (
            "Next steps: Pass --apply to stage accepted planned candidates, or --json for the "
            "full redacted report."
        )
    if status == "blocked":
        return (
            "Next steps: Resolve every rejected candidate listed above and re-run in dry-run mode."
        )
    return "Next steps: Run python -m mprovenAI.harness.run_gates ahead of committing."


def _format_planned_companions_line(raw: Any) -> str:
    """Render one concise summary line listing planned companion catalog additions."""
    if not isinstance(raw, Mapping) or not raw:
        return ""
    parts = [
        f"{cat} ({', '.join(ids)})"
        for cat, raw_ids in sorted(raw.items())
        if (ids := _str_list(raw_ids))
    ]
    return f"Planned companions: {'; '.join(parts)}" if parts else ""


def format_ingest_summary(report: Mapping[str, Any]) -> str:
    """Render a concise, secret/PII-redacted plain-English ingestion summary card."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    status = str(redacted.get("status", "blocked"))
    source = str(redacted.get("source", "manual"))
    mutated = "yes" if redacted.get("catalogs_mutated") else "no"
    dry_run = bool(redacted.get("dry_run"))
    mode_label = (
        f"dry-run (catalogs mutated: {mutated})"
        if dry_run
        else f"apply (catalogs mutated: {mutated})"
    )
    accepted_ids = _str_list(redacted.get("accepted_ids"))
    accepted_preview = f" ({', '.join(accepted_ids)})" if accepted_ids else ""
    rejected_lines = _format_rejected_lines(redacted.get("rejected_entries"))
    warning_lines = _format_warning_lines(redacted.get("similarity_warnings"))
    written_files = _str_list(redacted.get("written_files"))

    lines = [
        "=== mprovenAI Catalog Ingestion Summary ===",
        f"Status: {status}",
        f"Source: {source}",
        f"Mode: {mode_label}",
        f"Accepted: {int(redacted.get('accepted_count', len(accepted_ids)))}{accepted_preview}",
        f"Rejected: {int(redacted.get('rejected_count', len(rejected_lines)))}",
        *rejected_lines,
        f"Similarity warnings: {len(warning_lines)}",
        *warning_lines,
    ]
    if companion_line := _format_planned_companions_line(redacted.get("planned_companions")):
        lines.append(companion_line)
    if written_files:
        lines.append(f"Written files: {', '.join(written_files)}")
    if summary := str(redacted.get("summary", "")).strip():
        lines.append(f"Summary: {summary}")
    lines.append(_next_steps_line(status, dry_run))
    return "\n".join(lines)


def _export_contract_cli(args: argparse.Namespace) -> int:
    """Write the ingestion contract and print a compact card or redacted JSON."""
    destination = write_ingestion_contract(
        Path(args.workspace),
        Path(args.output) if args.output else None,
    )
    if args.json_output:
        payload = dict(
            redact_payload_values(
                {
                    "status": "written",
                    "path": str(destination),
                    "bytes": destination.stat().st_size,
                    "catalogs_mutated": False,
                },
                redact_pii=True,
            )
        )
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_contract_export_summary(destination, Path(args.workspace)))
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    batch_runner: Callable[..., Mapping[str, Any]] | None = None,
) -> int:
    """Execute ``python -m adapters.ingest`` and print a summary card or redacted JSON."""
    args = build_ingest_arg_parser().parse_args(list(argv) if argv is not None else None)
    if args.export_contract:
        return _export_contract_cli(args)
    batch_path = args.input if isinstance(args.input, str) else ""
    if not batch_path.strip():
        print("Next steps: Pass --input PATH, or pass --export-contract.")
        return 1
    runner: Callable[..., Mapping[str, Any]] = batch_runner or ingest_candidate_batch
    raw_report = runner(
        Path(batch_path),
        workspace_root=Path(args.workspace),
        source=args.source,
        apply=bool(args.apply),
        near_duplicate_threshold=float(args.near_duplicate_threshold),
        similarity_warning_threshold=float(args.warning_threshold),
    )
    redacted = dict(redact_payload_values(raw_report, redact_pii=True))
    if args.json_output:
        print(json.dumps(redacted, indent=2, sort_keys=True))
    else:
        print(format_ingest_summary(redacted))
    return 0 if redacted.get("status") in {"validated", "applied"} else 1


__all__ = [
    "build_ingest_arg_parser",
    "format_ingest_summary",
    "main",
]
