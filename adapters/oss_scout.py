"""Read-only OSS pattern scout facade and CLI verb for ``python -m adapters.cli scout-oss``."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.oss_scout_parts.assessment import (
    APPROVED_OSS_LICENSES,
    REVIEW_OSS_LICENSES,
    assess_license_fit,
    assess_security_fit,
    evaluate_oss_candidate,
    synthesize_planned_tool_candidate,
)
from adapters.oss_scout_parts.pipeline import scout_oss_patterns
from adapters.oss_scout_parts.sources import (
    DEFAULT_GITHUB_SECRET_REF,
    DEFAULT_OSS_SCOUT_TIMEOUT_SECONDS,
    GITHUB_API_BASE,
    MAX_README_EXCERPT_CHARS,
    fetch_github_repo_candidate,
    load_oss_candidates_input,
    normalize_repo_slug,
    resolve_optional_github_token,
)
from mprovenAI.harness.runtime_policy import redact_payload_values


def format_oss_scout_summary(report: Mapping[str, Any]) -> str:
    """Render a concise plain-English, secret/PII-redacted summary of OSS scout findings."""
    redacted = dict(redact_payload_values(dict(report), redact_pii=True))
    counts = redacted.get("counts") or {}
    lines = [
        "=== mprovenAI OSS Pattern Scout & Adapter Adoption ===",
        (
            f"Candidates: total={int(counts.get('total') or 0)} | "
            f"adopt={int(counts.get('adopt_behind_adapter') or 0)} | "
            f"review={int(counts.get('review_required') or 0)} | "
            f"reject={int(counts.get('reject') or 0)}"
        ),
    ]
    assessments = redacted.get("assessments")
    if isinstance(assessments, list) and assessments:
        lines.append(
            f"{'Candidate':<28} {'License':<18} {'Security':<16} {'Decision':<22} {'Kind'}"
        )
        lines.append("-" * 102)
        for row in assessments:
            if not isinstance(row, Mapping):
                continue
            cid = str(row.get("candidate_id") or "")[:28]
            lic = f"{row.get('license', '?')} ({row.get('license_fit', '?')})"[:18]
            sec = str(row.get("security_fit") or "?")[:16]
            dec = str(row.get("adoption_decision") or "?")[:22]
            kind = str(row.get("source_kind") or "oss_manifest")
            lines.append(f"{cid:<28} {lic:<18} {sec:<16} {dec:<22} {kind}")
    else:
        lines.append(
            "Zero OSS candidates supplied; pass --repo <owner/name> or --input <file.json>."
        )
    preview = redacted.get("ingest_dry_run_preview")
    if isinstance(preview, Mapping):
        lines.append(
            f"Ingest dry-run preview: status={preview.get('status')} "
            f"(accepted={int(preview.get('accepted_count') or 0)}, "
            f"rejected={int(preview.get('rejected_count') or 0)})"
        )
    if staged := redacted.get("staged_proposal_path"):
        lines.append(f"Staged proposal file (outside catalogs/): {staged}")
    if errs := redacted.get("errors"):
        lines.append("Notes: " + "; ".join(str(e) for e in errs))
    lines.append(f"Catalogs mutated: {bool(redacted.get('catalogs_mutated', False))}")
    return "\n".join(lines)


def add_scout_oss_parser(verbs: Any) -> None:
    """Register the read-only ``scout-oss`` verb on ``adapters.cli``."""
    parser = verbs.add_parser(
        "scout-oss",
        help="Scout OSS repos and patterns read-only with license and security fit checks.",
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="OWNER/REPO",
        help="Public GitHub repository slug or URL to scout read-only (repeatable).",
    )
    parser.add_argument(
        "--input",
        dest="manifest_input",
        default=None,
        metavar="PATH",
        help="Optional JSON manifest of OSS, Google research notebook, or legacy patterns.",
    )
    parser.add_argument(
        "--stage-out",
        default=None,
        metavar="PATH",
        help="Optional output path strictly outside catalogs/ for staged adoption proposals.",
    )
    parser.add_argument("--no-readme", action="store_true")
    parser.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    parser.add_argument("--workspace", default=".", metavar="PATH")
    parser.add_argument("--no-prompt", action="store_true")
    parser.add_argument("--json", action="store_true", dest="json_output")


def handle_scout_oss(args: argparse.Namespace) -> int:
    """Dispatch ``python -m adapters.cli scout-oss`` strictly read-only."""
    repos = list(getattr(args, "repo", None) or ())
    manifest = getattr(args, "manifest_input", None)
    if not repos and not manifest:
        print("Next steps: Pass at least one --repo OWNER/REPO or --input manifest.json.")
        return 1
    report = scout_oss_patterns(
        workspace_root=Path(str(getattr(args, "workspace", "."))),
        repos=repos,
        manifest_input=manifest,
        stage_out=getattr(args, "stage_out", None),
        preferred_secret_backend=getattr(args, "secret_backend", None),
        fetch_readme=not bool(getattr(args, "no_readme", False)),
    )
    if getattr(args, "json_output", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_oss_scout_summary(report))
    return 0 if report.get("status") == "ok" else 1


__all__ = [
    "APPROVED_OSS_LICENSES",
    "DEFAULT_GITHUB_SECRET_REF",
    "DEFAULT_OSS_SCOUT_TIMEOUT_SECONDS",
    "GITHUB_API_BASE",
    "MAX_README_EXCERPT_CHARS",
    "REVIEW_OSS_LICENSES",
    "add_scout_oss_parser",
    "assess_license_fit",
    "assess_security_fit",
    "evaluate_oss_candidate",
    "fetch_github_repo_candidate",
    "format_oss_scout_summary",
    "handle_scout_oss",
    "load_oss_candidates_input",
    "normalize_repo_slug",
    "resolve_optional_github_token",
    "scout_oss_patterns",
    "synthesize_planned_tool_candidate",
]
