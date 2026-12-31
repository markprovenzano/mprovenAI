"""Thin plain-English entrypoint for ``python -m adapters.cli``.

Verbs: ``doctor``, ``check``, ``ingest``, ``build``, ``maintain``, ``onboard-model``,
``discover-trending``, ``scout-oss``, ``drain``, and ``triage``.
Existing ``adapters.*`` module CLIs stay available.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.cli import main as dogfood_main
from adapters.ingest_parts.cli import main as ingest_main
from adapters.model_check_parts.cli import main as model_check_main
from adapters.onboarding_parts.model_health import (
    ModelHealthRequest,
    format_model_health_summary,
    maintain_model_slots,
)
from adapters.onboarding_parts.model_onboard_cli import (
    add_onboard_model_parser,
    handle_onboard_model,
)
from adapters.oss_scout import add_scout_oss_parser, handle_scout_oss
from adapters.quota_engine.drain.planner import add_drain_parser, handle_drain
from adapters.secret_parts.unlock_prompt import offer_bitwarden_unlock
from adapters.trending_model_scout import (
    add_discover_trending_parser,
    handle_discover_trending,
)
from adapters.triage_parts.cli import add_triage_parser, handle_triage
from mprovenAI.harness.runtime_policy import redact_payload_values

Handler = Callable[[argparse.Namespace], int]


def build_unified_cli_parser() -> argparse.ArgumentParser:
    """Create the argument parser for ``python -m adapters.cli``."""
    parser = argparse.ArgumentParser(
        prog="python -m adapters.cli",
        description="Plain-English commands for health, checks, ingestion, builds, and upkeep.",
    )
    verbs = parser.add_subparsers(dest="verb", required=True)
    _add_doctor(verbs)
    _add_check(verbs)
    _add_ingest(verbs)
    _add_build(verbs)
    _add_maintain(verbs)
    add_onboard_model_parser(verbs)
    add_discover_trending_parser(verbs)
    add_scout_oss_parser(verbs)
    add_drain_parser(verbs)
    add_triage_parser(verbs)
    return parser


_LIVE_UNLOCK_VERBS = frozenset(
    {"doctor", "check", "triage", "build", "maintain", "discover-trending", "scout-oss", "drain"}
)


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    """Add the shared ``--json`` flag."""
    parser.add_argument("--json", action="store_true", dest="json_output")


def _add_no_prompt(parser: argparse.ArgumentParser) -> None:
    """Add the shared opt-out for the interactive Bitwarden reminder."""
    parser.add_argument("--no-prompt", action="store_true")


def _add_doctor(verbs: Any) -> None:
    """Register the ``doctor`` verb."""
    parser = verbs.add_parser("doctor", help="Run a runtime health check.")
    parser.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    parser.add_argument("--show-paused", action="store_true")
    parser.add_argument("--show-watchlist", action="store_true")
    parser.add_argument("--probe-watchlist", action="store_true")
    parser.add_argument("--show-deferred", action="store_true")
    parser.add_argument("--show-discovered", action="store_true")
    parser.add_argument("--refresh-models", action="store_true")
    parser.add_argument("--compute-cloud", action="store_true")
    parser.add_argument("--quota", action="store_true")
    parser.add_argument("--show-billing-gated", action="store_true")
    parser.add_argument("--unlock-billing-provider", default=None, metavar="PROVIDER")
    _add_no_prompt(parser)
    _add_json_flag(parser)


def _add_check(verbs: Any) -> None:
    """Register the ``check`` verb."""
    parser = verbs.add_parser("check", help="Run one unpinned drafter and checker gate loop.")
    parser.add_argument("prompt", help="Plain-English prompt.")
    parser.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    parser.add_argument("--allow-same-family", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    _add_no_prompt(parser)
    _add_json_flag(parser)


def _add_ingest(verbs: Any) -> None:
    """Register the ``ingest`` verb."""
    parser = verbs.add_parser("ingest", help="Validate a batch or export the ingestion contract.")
    parser.add_argument("batch", nargs="?", default=None, help="Candidate batch JSON path.")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--export-contract", action="store_true")
    parser.add_argument("--workspace", default=".", metavar="PATH")
    parser.add_argument("--output", default=None, metavar="PATH")
    _add_json_flag(parser)


def _add_build(verbs: Any) -> None:
    """Register the ``build`` verb."""
    parser = verbs.add_parser("build", help="Run the dogfood builder.")
    parser.add_argument("task", help="Plain-English atomic task.")
    parser.add_argument("--workspace", default=".", metavar="PATH")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    _add_no_prompt(parser)
    _add_json_flag(parser)


def _add_maintain(verbs: Any) -> None:
    """Register the ``maintain`` verb."""
    parser = verbs.add_parser("maintain", help="Propose model-health pause updates.")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--refresh-models", action="store_true")
    parser.add_argument("--workspace", default=".", metavar="PATH")
    parser.add_argument("--eval-traces", default=None, metavar="PATH")
    parser.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    _add_no_prompt(parser)
    _add_json_flag(parser)


_DOCTOR_BOOL_FLAGS: tuple[tuple[str, str], ...] = (
    ("show_paused", "--show-paused"),
    ("show_watchlist", "--show-watchlist"),
    ("probe_watchlist", "--probe-watchlist"),
    ("show_deferred", "--show-deferred"),
    ("show_discovered", "--show-discovered"),
    ("refresh_models", "--refresh-models"),
    ("compute_cloud", "--compute-cloud"),
    ("quota", "--quota"),
    ("show_billing_gated", "--show-billing-gated"),
    ("no_prompt", "--no-prompt"),
    ("json_output", "--json"),
)


def doctor_argv(args: argparse.Namespace) -> list[str]:
    """Build ``model_check`` arguments for ``doctor`` with auto-probe."""
    argv = ["--doctor", "--auto-probe"]
    if args.secret_backend:
        argv.extend(["--secret-backend", str(args.secret_backend)])
    if getattr(args, "unlock_billing_provider", None):
        argv.extend(["--unlock-billing-provider", str(args.unlock_billing_provider)])
    for attr, flag in _DOCTOR_BOOL_FLAGS:
        if getattr(args, attr, False):
            argv.append(flag)
    return argv


def check_argv(args: argparse.Namespace) -> list[str]:
    """Build an unpinned gate-loop argv with auto-probe and audit-verdict checks."""
    argv = [
        "--gate-loop",
        "--auto-probe",
        "--expect-audit-verdict",
        "--prompt",
        str(args.prompt),
        "--input-text",
        str(args.prompt),
    ]
    if getattr(args, "secret_backend", None):
        argv.extend(["--secret-backend", str(args.secret_backend)])
    if getattr(args, "allow_same_family", False):
        argv.append("--allow-same-family")
    if getattr(args, "verbose", False):
        argv.append("--verbose")
    if args.json_output:
        argv.append("--json")
    return argv


def ingest_argv(args: argparse.Namespace) -> list[str] | None:
    """Build ``ingest`` arguments, or None when the verb needs a batch or export flag."""
    if args.export_contract:
        argv = ["--export-contract", "--workspace", str(args.workspace)]
        if args.output:
            argv.extend(["--output", str(args.output)])
        if args.json_output:
            argv.append("--json")
        return argv
    if not args.batch:
        return None
    argv = ["--input", str(args.batch), "--workspace", str(args.workspace)]
    if args.apply:
        argv.append("--apply")
    if args.json_output:
        argv.append("--json")
    return argv


def repository_root() -> Path:
    """Return the mprovenAI repository root that contains this adapter package."""
    return Path(__file__).resolve().parents[1]


def workspace_is_external(workspace: str, repo_root: Path | None = None) -> bool:
    """Return True when ``workspace`` resolves outside the repository root."""
    root = (repo_root or repository_root()).resolve()
    target = Path(workspace).expanduser().resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return True
    return False


def build_argv(args: argparse.Namespace) -> list[str]:
    """Build ``dogfood`` arguments with auto-probe and external-workspace detection."""
    argv = ["--task", str(args.task), "--workspace", str(args.workspace), "--auto-probe"]
    if workspace_is_external(str(args.workspace)):
        argv.append("--external-workspace")
    if args.dry_run:
        argv.append("--dry-run")
    if getattr(args, "secret_backend", None):
        argv.extend(["--secret-backend", str(args.secret_backend)])
    if getattr(args, "allow_same_family", False):
        argv.append("--allow-same-family")
    if getattr(args, "verbose", False):
        argv.append("--verbose")
    if args.json_output:
        argv.append("--json")
    return argv


def _handle_doctor(args: argparse.Namespace) -> int:
    """Dispatch ``doctor`` to the model-check CLI."""
    return int(model_check_main(doctor_argv(args)))


def _handle_check(args: argparse.Namespace) -> int:
    """Dispatch ``check`` to the model-check gate loop."""
    return int(model_check_main(check_argv(args)))


def _handle_ingest(args: argparse.Namespace) -> int:
    """Dispatch ``ingest`` to the catalog ingestion CLI."""
    argv = ingest_argv(args)
    if argv is None:
        print("Next steps: Pass a batch JSON path, or pass --export-contract.")
        return 1
    return int(ingest_main(argv))


def _handle_build(args: argparse.Namespace) -> int:
    """Dispatch ``build`` to the dogfood CLI."""
    return int(dogfood_main(build_argv(args)))


def _handle_maintain(args: argparse.Namespace) -> int:
    """Run model-health maintenance and print a compact card."""
    workspace = Path(args.workspace)
    raw_traces = getattr(args, "eval_traces", None)
    default_traces = workspace / "ledger" / "eval_traces.jsonl"
    traces_path = (
        Path(str(raw_traces))
        if raw_traces
        else (default_traces if default_traces.is_file() else None)
    )
    report = maintain_model_slots(
        ModelHealthRequest(
            workspace_root=workspace,
            apply=bool(args.apply),
            probe=True,
            refresh_models=bool(getattr(args, "refresh_models", False)),
            eval_traces_path=traces_path,
            preferred_secret_backend=getattr(args, "secret_backend", None),
        )
    )
    redacted = dict(redact_payload_values(report, redact_pii=True))
    if args.json_output:
        print(json.dumps(redacted, indent=2, sort_keys=True))
    else:
        print(format_model_health_summary(redacted))
    return 0 if redacted.get("status") in {"dry_run", "applied"} else 1


def _default_handlers() -> dict[str, Handler]:
    """Return the live verb handlers."""
    return {
        "doctor": _handle_doctor,
        "check": _handle_check,
        "ingest": _handle_ingest,
        "build": _handle_build,
        "maintain": _handle_maintain,
        "onboard-model": handle_onboard_model,
        "discover-trending": handle_discover_trending,
        "scout-oss": handle_scout_oss,
        "drain": handle_drain,
        "triage": handle_triage,
    }


def run_unified_cli(
    argv: Sequence[str] | None = None,
    *,
    handlers: Mapping[str, Handler] | None = None,
) -> int:
    """Parse ``argv`` and dispatch one unified CLI verb."""
    args = build_unified_cli_parser().parse_args(list(argv) if argv is not None else None)
    if handlers is None:
        _offer_live_unlock(args)
    table = dict(handlers) if handlers is not None else _default_handlers()
    handler = table.get(str(args.verb))
    if handler is None:
        print(f"Next steps: Choose one of {', '.join(sorted(_default_handlers()))}.")
        return 1
    return int(handler(args))


def _offer_live_unlock(args: argparse.Namespace) -> None:
    """Offer a Bitwarden unlock on interactive doctor, check, triage, build, and maintain runs."""
    if str(args.verb) not in _LIVE_UNLOCK_VERBS:
        return
    offer_bitwarden_unlock(
        secret_backend=getattr(args, "secret_backend", None),
        no_prompt=bool(getattr(args, "no_prompt", False)),
        stdin_is_tty=sys.stdin.isatty(),
        environ=os.environ,
        secrets_catalog_path=repository_root() / "catalogs" / "secrets.json",
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for ``python -m adapters.cli``."""
    return run_unified_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
