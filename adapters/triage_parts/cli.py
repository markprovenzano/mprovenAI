"""Argument binding for ``python -m adapters.cli triage``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mprovenAI.harness.runtime_policy import redact_payload_values

from .pipeline import TriageRequest, run_triage
from .summary import format_triage_summary


def add_triage_parser(verbs: Any) -> None:
    """Register the ``triage`` verb on the unified CLI parser."""
    parser = verbs.add_parser(
        "triage",
        help="Classify raw ideas and stage or publish one planned catalog batch.",
    )
    parser.add_argument("--from-path", action="append", default=[], metavar="PATH")
    parser.add_argument("--from-gdoc", action="store_true")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--reprocess", action="store_true")
    parser.add_argument(
        "--reprocess-staged",
        action="store_true",
        help="Re-run items that were staged in a dry run while keeping published items skipped.",
    )
    parser.add_argument("--no-prompt", action="store_true")
    parser.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument(
        "--keep-hopper-cards",
        action="store_true",
        help="Keep published cards in the hopper Google Doc after opening a pull request.",
    )
    parser.add_argument(
        "--stakes",
        choices=["low", "medium", "high"],
        default=None,
        help="Reviewer stakes depth (low=1 reviewer, medium/high=2+ distinct-provider reviewers).",
    )
    parser.add_argument("--harness-id", default="dev", help="Harness profile ID (default: dev).")
    parser.add_argument("--workspace", default=".", metavar="PATH")
    parser.add_argument("--json", action="store_true", dest="json_output")


def handle_triage(args: Any) -> int:
    """Run a dry-run triage and print a compact summary."""
    paths = tuple(args.from_path or ())
    if not paths and not args.from_gdoc:
        print("Next steps: Pass --from-path <file_or_dir> or --from-gdoc.")
        return 1
    report = run_triage(
        TriageRequest(
            workspace_root=Path(args.workspace),
            from_paths=paths,
            from_gdoc=bool(args.from_gdoc),
            limit=int(args.limit),
            reprocess=bool(args.reprocess),
            reprocess_staged=bool(getattr(args, "reprocess_staged", False)),
            secret_backend=getattr(args, "secret_backend", None),
            publish=bool(getattr(args, "publish", False)),
            keep_hopper_cards=bool(getattr(args, "keep_hopper_cards", False)),
            harness_id=str(getattr(args, "harness_id", "dev") or "dev"),
            stakes=getattr(args, "stakes", None),
        )
    )
    redacted = dict(redact_payload_values(report, redact_pii=True))
    if args.json_output:
        print(json.dumps(redacted, indent=2, sort_keys=True))
    else:
        print(format_triage_summary(redacted))
    return 0 if redacted.get("status") == "completed" else 1
