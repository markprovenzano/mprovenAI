"""Plain-English CLI runner for ``python -m adapters.dogfood``."""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.budget import format_budget_summary_lines
from adapters.dogfood_parts.budget_state import (
    add_dogfood_budget_args,
    extract_dogfood_budget_overrides,
)
from adapters.dogfood_parts.budget_state import (
    collect_dogfood_cli_models as _collect_models_summary,
)
from adapters.dogfood_parts.loop import DEFAULT_HARNESS_ID, run_dogfood_builder_loop
from adapters.model_check_parts.reviewer_routing import format_participants_lines
from adapters.promote_parts.pr_boundary import promote_dogfood_result_via_pr
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_SUMMARY_DIFF_CHARS = 2400


def build_dogfood_arg_parser() -> argparse.ArgumentParser:
    """Create the argument parser for ``python -m adapters.dogfood``."""
    parser = argparse.ArgumentParser(
        prog="python -m adapters.dogfood",
        description=(
            "Run one bounded, workspace-confined autonomous dogfood builder loop "
            "awaiting explicit human review ahead of Git commit, push, or PR steps."
        ),
    )
    parser.add_argument("--task", required=True, help="Plain-English atomic slice goal.")
    parser.add_argument("--target-file", action="append", default=[], metavar="PATH")
    parser.add_argument("--test-target", action="append", default=[], metavar="TARGET")
    parser.add_argument("--workspace", default=".", metavar="PATH")
    parser.add_argument("--external-workspace", action="store_true")
    parser.add_argument("--catalog-root", default=None, metavar="PATH")
    parser.add_argument("--trajectory-log", default=None, metavar="PATH")
    parser.add_argument("--routing-feedback", default=None, metavar="PATH")
    parser.add_argument("--auto-probe", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-catalog-edits", action="store_true")
    parser.add_argument("--scoped-gates", action="store_true")
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--max-retries", type=int, default=None, metavar="N")
    add_dogfood_budget_args(parser)
    parser.add_argument("--slot", default=None, metavar="SLOT_ID")
    parser.add_argument("--checker-slot", default=None, metavar="SLOT_ID")
    parser.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    parser.add_argument("--harness-id", default=DEFAULT_HARNESS_ID)
    parser.add_argument("--stakes", choices=["low", "medium", "high"], default=None)
    parser.add_argument("--single-diff", action="store_true")
    parser.add_argument("--max-changed-files", type=int, default=None, metavar="N")
    parser.add_argument("--audit-log", default=None, metavar="PATH")
    parser.add_argument("--open-pr", action="store_true")
    parser.add_argument("--json", action="store_true", dest="json_output")
    return parser


def _format_claim_line(result: Mapping[str, Any]) -> str:
    claim = result.get("claim_verification")
    if not isinstance(claim, Mapping):
        return "not executed"
    state = "verified" if claim.get("passed") else "unverified"
    summary = str(claim.get("summary", "")).strip()
    return f"{state} — {summary}" if summary else state


def _format_verification_line(result: Mapping[str, Any]) -> str:
    """Render one concise plain-English line describing deterministic verification outcome."""
    verif = result.get("verification")
    if not isinstance(verif, Mapping):
        return "not executed"
    state = "passed" if verif.get("passed") else str(verif.get("status", "failed"))
    summary = str(verif.get("summary", "")).strip()
    return f"{state} — {summary}" if summary else state


def _format_checker_line(result: Mapping[str, Any]) -> str:
    """Render one concise plain-English line describing cross-model diff agreement."""
    verdict = result.get("checker_verdict")
    if not isinstance(verdict, Mapping):
        return "not executed"
    agreement = str(verdict.get("agreement_status", "unknown"))
    summary = str(verdict.get("agreement_summary", "")).strip()
    return f"{agreement} — {summary}" if summary else agreement


def _format_mode_label(redacted: Mapping[str, Any]) -> str:
    """Format concise dry-run, rollback, and external-workspace mode metadata."""
    rolled = "yes" if redacted.get("rolled_back") else "no"
    kind = "dry-run" if redacted.get("dry_run") else "workspace edit"
    prefix = "external " if redacted.get("external_workspace") else ""
    return f"{prefix}{kind} (rolled back: {rolled})"


def format_dogfood_summary(
    result: Mapping[str, Any], *, max_diff_chars: int = DEFAULT_SUMMARY_DIFF_CHARS
) -> str:
    """Render a concise, secret/PII-redacted plain-English summary card for stdout."""
    redacted = dict(redact_payload_values(result, redact_pii=True))
    status = str(redacted.get("status", "unknown"))
    summary = str(redacted.get("summary", "")).strip()
    selected, attempted = _collect_models_summary(redacted)
    raw_files = redacted.get("changed_files")
    changed_files = [str(f) for f in raw_files] if isinstance(raw_files, Sequence) else []
    diff_preview = str(redacted.get("diff_preview", "")).strip()
    if len(diff_preview) > max_diff_chars:
        diff_preview = diff_preview[: max(0, max_diff_chars - 16)] + "\n...[truncated]"

    lines = [
        "=== mprovenAI Dogfood Builder Summary ===",
        f"Status: {status}",
        f"Summary: {summary}",
        f"Mode: {_format_mode_label(redacted)}",
        *format_participants_lines(
            redacted.get("participants")
            if isinstance(redacted.get("participants"), Mapping)
            else None
        ),
        f"Models selected: {', '.join(selected) or 'custom callback / none'}",
        f"Models attempted: {', '.join(attempted) or 'none recorded'}",
        f"Verification: {_format_verification_line(redacted)}",
        f"Claim verification: {_format_claim_line(redacted)}",
        f"Checker agreement: {_format_checker_line(redacted)}",
        f"Changed files: {', '.join(changed_files) or 'none'}",
        "Diff preview:",
        diff_preview or "(empty)",
    ]
    if traj := str(redacted.get("trajectory_log_path") or "").strip():
        lines.append(f"Trajectory log: {traj}")
    lines.extend(format_budget_summary_lines(redacted.get("budget_guardrails")))
    if redacted.get("routing_feedback_applied"):
        lines.append("Routing feedback: applied")
    pr_promo = redacted.get("pr_promotion")
    if isinstance(pr_promo, Mapping) and (pr_url := str(pr_promo.get("pr_url") or "").strip()):
        lines.append(f"Pull request: {pr_url}")
    lines.append(
        "Human approval required: review the verified diff and run Git commit, push, "
        "and pull request commands manually."
    )
    return "\n".join(lines)


def _maybe_attach_pr_promotion(args: Any, redacted: dict[str, Any]) -> None:
    """Promote a verified dogfood diff via feature-branch PR when ``--open-pr`` is set."""
    if getattr(args, "open_pr", False) and redacted.get("status") == "ready_for_approval":
        redacted["pr_promotion"] = promote_dogfood_result_via_pr(
            redacted,
            workspace_root=args.workspace,
            task_prompt=args.task,
            dry_run=bool(args.dry_run),
        )


def _build_dogfood_extra_kwargs(args: Any) -> dict[str, Any]:
    """Build optional keyword overrides for ``run_dogfood_builder_loop`` from CLI args."""
    extra_kwargs: dict[str, Any] = {
        k: v
        for k, v in (
            ("drafter_slot_id", args.slot),
            ("checker_slot_id", args.checker_slot),
            ("preferred_secret_backend", args.secret_backend),
            ("catalog_root", args.catalog_root),
            ("trajectory_log_path", args.trajectory_log),
            ("routing_feedback_path", args.routing_feedback),
            ("stakes", getattr(args, "stakes", None)),
            ("audit_log_path", getattr(args, "audit_log", None)),
        )
        if v
    }
    if getattr(args, "single_diff", False):
        extra_kwargs["single_diff_only"] = True
    if getattr(args, "max_changed_files", None) is not None:
        extra_kwargs["max_changed_files"] = int(args.max_changed_files)
    if args.external_workspace:
        extra_kwargs["external_workspace"] = True
    if args.skip_tests:
        extra_kwargs["verification_options"] = {"run_tests_enabled": False}
    if budget_overrides := extract_dogfood_budget_overrides(args):
        extra_kwargs["budget_config"] = budget_overrides
    return extra_kwargs


def main(
    argv: Sequence[str] | None = None,
    *,
    loop_runner: Callable[..., Mapping[str, Any]] | None = None,
) -> int:
    """Run ``python -m adapters.dogfood`` and print a plain-English card or redacted JSON."""
    args = build_dogfood_arg_parser().parse_args(list(argv) if argv is not None else None)
    runner: Callable[..., Mapping[str, Any]] = loop_runner or run_dogfood_builder_loop
    extra_kwargs = _build_dogfood_extra_kwargs(args)
    raw_result = runner(
        args.task,
        args.workspace,
        target_files=tuple(args.target_file),
        test_targets=tuple(args.test_target),
        scoped_gates=bool(args.scoped_gates),
        auto_probe=bool(args.auto_probe),
        dry_run=bool(args.dry_run),
        max_retries=args.max_retries,
        harness_id=args.harness_id,
        protect_catalogs=not bool(args.allow_catalog_edits),
        **extra_kwargs,
    )
    redacted = dict(redact_payload_values(raw_result, redact_pii=True))
    _maybe_attach_pr_promotion(args, redacted)
    if args.json_output:
        print(json.dumps(redacted, indent=2, sort_keys=True))
    else:
        print(format_dogfood_summary(redacted))
    return 0 if redacted.get("status") == "ready_for_approval" else 1


__all__ = [
    "DEFAULT_SUMMARY_DIFF_CHARS",
    "build_dogfood_arg_parser",
    "format_dogfood_summary",
    "main",
]
