"""Plain-English CLI runner for ``python -m adapters.dogfood``.

Executes one bounded, workspace-confined dogfood builder loop with optional
target-file context injection, catalog auto-probe, dry-run rollback preview,
and explicit catalog-edit opt-in while keeping all Git commit, push, and pull
request actions strictly outside the CLI for human review.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.dogfood_parts.loop import DEFAULT_HARNESS_ID, run_dogfood_builder_loop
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
    parser.add_argument(
        "--target-file", action="append", default=[], metavar="PATH", help="Target context file."
    )
    parser.add_argument(
        "--test-target", action="append", default=[], metavar="TARGET", help="Unittest target."
    )
    parser.add_argument("--workspace", default=".", metavar="PATH", help="Workspace root path.")
    parser.add_argument(
        "--external-workspace",
        action="store_true",
        help="Run lightweight confined checks for an external low-stakes repository.",
    )
    parser.add_argument(
        "--catalog-root", default=None, metavar="PATH", help="Repository root for catalogs/."
    )
    parser.add_argument(
        "--trajectory-log", default=None, metavar="PATH", help="Optional redacted JSONL log path."
    )
    parser.add_argument(
        "--routing-feedback",
        default=None,
        metavar="PATH",
        help="Optional empirical routing_feedback.json path for dynamic --auto-probe routing.",
    )
    parser.add_argument(
        "--auto-probe", action="store_true", help="Auto-probe runtimes and secret backends."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Verify and review, then roll back workspace."
    )
    parser.add_argument(
        "--allow-catalog-edits",
        action="store_true",
        help="Explicitly unlock catalogs/ edits for this run (protected by default).",
    )
    parser.add_argument(
        "--scoped-gates", action="store_true", help="Scope deterministic gates to changed files."
    )
    parser.add_argument(
        "--skip-tests",
        action="store_true",
        help="Run deterministic gates while skipping unittest discovery for docs/catalog slices.",
    )
    parser.add_argument("--max-retries", type=int, default=None, metavar="N", help="Retry cap.")
    parser.add_argument("--slot", default=None, metavar="SLOT_ID", help="Explicit drafter slot.")
    parser.add_argument(
        "--checker-slot", default=None, metavar="SLOT_ID", help="Explicit checker slot."
    )
    parser.add_argument(
        "--secret-backend", default=None, metavar="ADAPTER_ID", help="Secret backend override."
    )
    parser.add_argument(
        "--harness-id", default=DEFAULT_HARNESS_ID, help="Harness profile ID (default: dev)."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit redacted JSON on stdout instead of the plain-English summary card.",
    )
    return parser


def _append_unique(items: list[str], value: Any) -> None:
    """Append trimmed non-blank string ``value`` into ``items`` preserving first-seen order."""
    if isinstance(value, str) and value.strip() and value.strip() not in items:
        items.append(value.strip())


def _extend_unique(items: list[str], raw_values: Any) -> None:
    """Extend ``items`` with unique non-blank strings from sequence ``raw_values``."""
    if isinstance(raw_values, Sequence) and not isinstance(raw_values, str | bytes):
        for val in raw_values:
            _append_unique(items, val)


def _collect_models_summary(result: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Collect deduplicated selected and attempted model slot IDs across attempts and review."""
    selected: list[str] = []
    attempted: list[str] = []
    raw_attempts = result.get("attempts")
    for entry in raw_attempts if isinstance(raw_attempts, Sequence) else ():
        if isinstance(entry, Mapping):
            _append_unique(selected, entry.get("drafter_slot_id"))
            _extend_unique(attempted, entry.get("attempted_models"))
    verdict = result.get("checker_verdict")
    if isinstance(verdict, Mapping):
        routing = verdict.get("routing")
        if isinstance(routing, Mapping):
            for role_key in ("drafter", "checker"):
                role_meta = routing.get(role_key)
                if isinstance(role_meta, Mapping):
                    _append_unique(selected, role_meta.get("model_id"))
        metrics = verdict.get("metrics")
        if isinstance(metrics, Mapping):
            _extend_unique(attempted, metrics.get("attempted_models"))
    return selected, attempted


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
        f"Models selected: {', '.join(selected) or 'custom callback / none'}",
        f"Models attempted: {', '.join(attempted) or 'none recorded'}",
        f"Verification: {_format_verification_line(redacted)}",
        f"Checker agreement: {_format_checker_line(redacted)}",
        f"Changed files: {', '.join(changed_files) or 'none'}",
        "Diff preview:",
        diff_preview or "(empty)",
    ]
    if traj := str(redacted.get("trajectory_log_path") or "").strip():
        lines.append(f"Trajectory log: {traj}")
    if redacted.get("routing_feedback_applied"):
        lines.append("Routing feedback: applied")
    lines.append(
        "Human approval required: review the verified diff and run Git commit, push, "
        "and pull request commands manually."
    )
    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    *,
    loop_runner: Callable[..., Mapping[str, Any]] | None = None,
) -> int:
    """Run ``python -m adapters.dogfood`` and print a plain-English card or redacted JSON."""
    args = build_dogfood_arg_parser().parse_args(list(argv) if argv is not None else None)
    runner: Callable[..., Mapping[str, Any]] = run_dogfood_builder_loop
    if loop_runner is not None:
        runner = loop_runner
    extra_kwargs: dict[str, Any] = {
        k: v
        for k, v in (
            ("drafter_slot_id", args.slot),
            ("checker_slot_id", args.checker_slot),
            ("preferred_secret_backend", args.secret_backend),
            ("catalog_root", args.catalog_root),
            ("trajectory_log_path", args.trajectory_log),
            ("routing_feedback_path", args.routing_feedback),
        )
        if v
    }
    if args.external_workspace:
        extra_kwargs["external_workspace"] = True
    if args.skip_tests:
        extra_kwargs["verification_options"] = {"run_tests_enabled": False}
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
