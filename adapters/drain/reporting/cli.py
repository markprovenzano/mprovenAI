"""Layer 6 Unified CLI parser registration and execution handler for ``drain``."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.drain.execution.modes import build_default_drain_job_runner
from adapters.drain.planning.planner import run_drain_session
from adapters.drain.reporting.brief import format_drain_plan
from adapters.quota_engine.compat_bridge import shared_quota_engine
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")


def _positive_int(raw: str) -> int:
    val = int(raw)
    if val < 1:
        raise argparse.ArgumentTypeError("value must be a positive integer (>= 1)")
    return val


def add_drain_parser(verbs: Any) -> None:
    """Register the ``drain`` verb on the unified CLI parser."""
    p = verbs.add_parser("drain", help="Plan or execute an offline / sleep window quota drain.")
    p.add_argument("--for", dest="for_duration", default=None, metavar="DURATION")
    p.add_argument("--until", dest="until_clock", default=None, metavar="HH:MM")
    p.add_argument("--mode", choices=["calibrate", "work", "mixed"], default="mixed")
    p.add_argument("--wake-buffer-minutes", type=int, default=None, metavar="N")
    p.add_argument("--max-cost-usd", type=float, default=None, metavar="USD")
    p.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    p.add_argument(
        "--max-parallel-lanes",
        type=_positive_int,
        default=None,
        metavar="N",
        help="Cap concurrent drain worker lanes to a positive integer N.",
    )
    p.add_argument(
        "--no-discovery",
        action="store_true",
        help="Run cataloged slots only, omitting uncataloged discovered candidates.",
    )
    for flag in (
        "--until-reset",
        "--use-post-reset-budget",
        "--ignore-proportional-pacing",
        "--no-prompt",
        "--dry-run",
    ):
        p.add_argument(flag, action="store_true")
    p.add_argument("--json", action="store_true", dest="json_output")


def handle_drain(args: argparse.Namespace, **overrides: Any) -> int:
    """Execute ``python -m adapters.cli drain`` with zero catalog mutation."""
    models = overrides.pop("models_catalog", None)
    if models is None:
        loaded, _err = load_catalog_payload(DEFAULT_MODELS_CATALOG_PATH)
        models = loaded if isinstance(loaded, Mapping) else {"models": []}
    mode = str(getattr(args, "mode", "mixed") or "mixed")
    dry_run = bool(getattr(args, "dry_run", False))
    sec_backend = getattr(args, "secret_backend", None)
    eval_hook, work_hook = overrides.pop("eval_hook", None), overrides.pop("work_hook", None)
    active_runner = overrides.pop("job_runner", None) or (
        None
        if dry_run
        else build_default_drain_job_runner(
            mode=mode,
            models_catalog=models,
            preferred_secret_backend=sec_backend,
            no_prompt=bool(getattr(args, "no_prompt", False)),
            workspace_root=overrides.get("workspace_root"),
            eval_hook=eval_hook,
            work_hook=work_hook,
        )
    )
    inc_disc = overrides.pop(
        "include_discovered_candidates",
        not bool(getattr(args, "no_discovery", False)),
    )
    max_lanes = overrides.pop("max_parallel_lanes", getattr(args, "max_parallel_lanes", None))
    result = run_drain_session(
        overrides.pop("engine", None) or shared_quota_engine(),
        models,
        mode=mode,
        for_duration=getattr(args, "for_duration", None),
        until_clock=getattr(args, "until_clock", None),
        until_reset=bool(getattr(args, "until_reset", False)),
        wake_buffer_minutes=getattr(args, "wake_buffer_minutes", None),
        use_post_reset_budget=bool(getattr(args, "use_post_reset_budget", False)),
        ignore_proportional_pacing=bool(getattr(args, "ignore_proportional_pacing", False)),
        max_cost_usd=getattr(args, "max_cost_usd", None),
        dry_run=dry_run,
        job_runner=active_runner,
        max_parallel_lanes=max_lanes,
        include_discovered_candidates=inc_disc,
        preferred_secret_backend=sec_backend,
        **overrides,
    )
    print(
        json.dumps(result, indent=2, sort_keys=True)
        if getattr(args, "json_output", False)
        else format_drain_plan(result)
    )
    return 0


__all__ = ["DEFAULT_MODELS_CATALOG_PATH", "add_drain_parser", "handle_drain"]
