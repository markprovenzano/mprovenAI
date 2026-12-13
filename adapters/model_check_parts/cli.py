"""Command-line entrypoint for ``python -m adapters.model_check``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from adapters import onboarding as _onboarding_mod

from .namespace import live_model_check
from .reports import _load_json_catalog, _write_json_report


def _parse_header_pairs(raw_headers: Sequence[str]) -> dict[str, str]:
    """Parse repeated ``KEY=VALUE`` CLI header flags into a clean dictionary."""
    parsed: dict[str, str] = {}
    for item in raw_headers:
        if "=" not in item:
            raise ValueError(f"header flag {item!r} must follow KEY=VALUE format")
        key, val = item.split("=", maxsplit=1)
        if not key.strip() or not val.strip():
            raise ValueError(f"header flag {item!r} requires non-blank key and value")
        parsed[key.strip()] = val.strip()
    return parsed


def _add_override_flags(parser: argparse.ArgumentParser) -> None:
    """Attach drafter and mismatch-checker transport override flags onto ``parser``."""
    parser.add_argument("--endpoint", help="Optional endpoint_url override.")
    parser.add_argument("--upstream-model", help="Optional upstream_model override.")
    parser.add_argument("--secret-ref", help="Optional secret:// reference override.")
    parser.add_argument("--user-agent", help="Optional HTTP User-Agent override.")
    parser.add_argument("--header", action="append", default=[], help="Extra header as KEY=VALUE.")
    parser.add_argument(
        "--checker-endpoint",
        help="Optional endpoint_url override for the mismatch checker.",
    )
    parser.add_argument(
        "--checker-upstream-model",
        help="Optional upstream_model override for the mismatch checker.",
    )
    parser.add_argument(
        "--checker-secret-ref",
        help="Optional secret:// reference override for the mismatch checker.",
    )
    parser.add_argument(
        "--checker-user-agent",
        help="Optional HTTP User-Agent override for the mismatch checker.",
    )
    parser.add_argument(
        "--checker-header",
        action="append",
        default=[],
        help="Extra mismatch-checker header as KEY=VALUE.",
    )


def _add_catalog_and_gate_flags(parser: argparse.ArgumentParser) -> None:
    """Attach catalog-path and unified Drafter-Checker-Gate loop flags onto ``parser``."""
    parser.add_argument(
        "--gate-loop",
        action="store_true",
        help="Run the unified Drafter-Checker-Gate loop emitting redacted metrics and trajectory.",
    )
    parser.add_argument(
        "--auto-probe",
        action="store_true",
        help="Probe runtimes and secrets into a live usage_snapshot ahead of --gate-loop routing.",
    )
    parser.add_argument(
        "--secret-backend",
        default=None,
        help="Optional active secret backend override from catalogs/secrets.json.",
    )
    parser.add_argument(
        "--expect-step-decision",
        action="store_true",
        help="Validate draft JSON output against step_decision.json in --gate-loop mode.",
    )
    parser.add_argument("--harness-id", default="dev", help="Harness profile ID for --gate-loop.")
    parser.add_argument(
        "--step-name",
        default="drafter_checker_gate",
        help="Step name recorded on emitted RL trajectory records.",
    )
    parser.add_argument(
        "--delegation-tier",
        default=None,
        help="Optional delegation_tier hint for dynamic slot resolution in --gate-loop mode.",
    )
    parser.add_argument(
        "--goal-complexity",
        default="standard",
        help="Goal complexity label (minimal, standard, high_stakes) for --gate-loop.",
    )
    parser.add_argument(
        "--models-catalog",
        default=str(live_model_check("DEFAULT_MODELS_CATALOG_PATH")),
    )
    parser.add_argument(
        "--routers-catalog",
        default=str(live_model_check("DEFAULT_ROUTERS_CATALOG_PATH")),
    )
    parser.add_argument(
        "--secrets-catalog",
        default=str(live_model_check("DEFAULT_SECRETS_CATALOG_PATH")),
    )
    parser.add_argument(
        "--model-capabilities",
        default=str(live_model_check("DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH")),
    )
    parser.add_argument(
        "--onboarding-profiles",
        default=str(live_model_check("DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH")),
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``python -m adapters.model_check``."""
    parser = live_model_check("argparse").ArgumentParser(
        description=(
            "Inspect cataloged model slots and run read-only drafter, checker, or gate-loop checks."
        )
    )
    parser.add_argument("--list-slots", action="store_true", help="List catalog slots and labels.")
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="Run redacted runtime discovery, secret-backend diagnostics, and live usage snapshot.",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Run interactive catalog-driven guided setup for local runtimes and secret backends.",
    )
    parser.add_argument("--slot", help="Primary model_id from catalogs/models.json.")
    parser.add_argument("--checker-slot", help="Optional second slot_id for mismatch checking.")
    parser.add_argument("--role", default=None, help="Role label or workflow_role filter.")
    parser.add_argument("--runtime-class", help="Optional runtime_class filter for --list-slots.")
    parser.add_argument("--provider-family", help="Optional provider_family filter for list mode.")
    parser.add_argument("--prompt", default="", help="Inline prompt text.")
    parser.add_argument("--prompt-file", help="Path to a UTF-8 file containing prompt text.")
    parser.add_argument("--input-text", default="", help="Inline input text.")
    parser.add_argument("--input-file", help="Path to a UTF-8 file containing input text.")
    parser.add_argument("--checker-prompt", default="", help="Custom prompt for --checker-slot.")
    parser.add_argument("--expect-json", action="store_true", help="Request JSON object output.")
    parser.add_argument("--probe-first", action="store_true", help="Run GET probe before chat.")
    parser.add_argument("--probe-only", action="store_true", help="Run GET probe only.")
    parser.add_argument("--output", help="Optional output JSON report path outside catalogs/.")
    _add_override_flags(parser)
    _add_catalog_and_gate_flags(parser)
    return parser


def _resolve_text_arg(inline_text: str, file_path: str | None) -> str:
    """Resolve inline CLI text or read UTF-8 content from ``file_path``."""
    if file_path:
        return live_model_check("Path")(file_path).read_text(encoding="utf-8")
    return inline_text


def _build_role_overrides(
    *,
    endpoint: str | None,
    upstream_model: str | None,
    secret_ref: str | None,
    user_agent: str | None,
    raw_headers: Sequence[str],
) -> dict[str, Any]:
    """Assemble role transport override mapping from parsed CLI flags."""
    return {
        "endpoint_url": endpoint,
        "upstream_model": upstream_model,
        "secret_ref": secret_ref,
        "extra_headers": _parse_header_pairs(raw_headers) if raw_headers else None,
        "user_agent": user_agent,
    }


def _build_cli_goal(args: argparse.Namespace) -> dict[str, Any]:
    """Build a compact goal envelope from CLI flags for ``--gate-loop`` routing."""
    goal: dict[str, Any] = {"complexity": args.goal_complexity}
    if isinstance(args.delegation_tier, str) and args.delegation_tier.strip():
        goal["delegation_tier"] = args.delegation_tier.strip()
    return goal


def _dispatch_cli_execution(  # noqa: PLR0913
    args: argparse.Namespace,
    *,
    models_catalog: Mapping[str, Any],
    routers_catalog: Mapping[str, Any] | None,
    secrets_catalog: Mapping[str, Any],
    model_capabilities: Mapping[str, Any] | None,
    onboarding_profiles: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Dispatch CLI arguments to gate-loop, drafter+checker, or single-slot execution."""
    prompt = _resolve_text_arg(args.prompt, args.prompt_file)
    input_text = _resolve_text_arg(args.input_text, args.input_file)
    drafter_overrides = _build_role_overrides(
        endpoint=args.endpoint,
        upstream_model=args.upstream_model,
        secret_ref=args.secret_ref,
        user_agent=args.user_agent,
        raw_headers=args.header,
    )
    checker_overrides = _build_role_overrides(
        endpoint=args.checker_endpoint,
        upstream_model=args.checker_upstream_model,
        secret_ref=args.checker_secret_ref,
        user_agent=args.checker_user_agent,
        raw_headers=args.checker_header,
    )
    default_checker_prompt = (
        "Inspect the draft against the prompt and input text and list any mismatches."
    )
    if args.gate_loop:
        return dict(
            live_model_check("run_drafter_checker_gate_loop")(
                prompt,
                input_text,
                drafter_slot_id=args.slot,
                checker_slot_id=args.checker_slot,
                checker_prompt=args.checker_prompt or default_checker_prompt,
                harness_id=args.harness_id,
                step_name=args.step_name,
                goal=_build_cli_goal(args),
                models_catalog=models_catalog,
                routers_catalog=routers_catalog,
                secrets_catalog=secrets_catalog,
                model_capabilities=model_capabilities,
                onboarding_profiles=onboarding_profiles,
                drafter_overrides=drafter_overrides,
                checker_overrides=checker_overrides,
                expect_step_decision=bool(args.expect_step_decision or args.expect_json),
                probe_first=args.probe_first,
                auto_probe=args.auto_probe,
                preferred_secret_backend=args.secret_backend,
                output_path=args.output,
            )
        )
    if not args.slot:
        raise SystemExit(
            "--slot is required unless --list-slots, --doctor, --setup, or --gate-loop is set"
        )
    if args.checker_slot:
        return dict(
            live_model_check("run_drafter_and_checker")(
                args.slot,
                args.checker_slot,
                prompt,
                input_text,
                checker_prompt=args.checker_prompt or default_checker_prompt,
                models_catalog=models_catalog,
                secrets_catalog=secrets_catalog,
                model_capabilities=model_capabilities,
                onboarding_profiles=onboarding_profiles,
                drafter_overrides=drafter_overrides,
                checker_overrides=checker_overrides,
                drafter_expect_json=args.expect_json,
                probe_first=args.probe_first,
                output_path=args.output,
            )
        )
    return dict(
        live_model_check("run_model_check")(
            args.slot,
            prompt,
            input_text,
            role=args.role or "drafter",
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            model_capabilities=model_capabilities,
            onboarding_profiles=onboarding_profiles,
            endpoint_url_override=drafter_overrides["endpoint_url"],
            upstream_model_override=drafter_overrides["upstream_model"],
            secret_ref_override=drafter_overrides["secret_ref"],
            extra_headers=drafter_overrides["extra_headers"],
            user_agent=drafter_overrides["user_agent"],
            expect_json=args.expect_json,
            probe_first=args.probe_first,
            probe_only=args.probe_only,
            output_path=args.output,
        )
    )


def _run_doctor_cli(
    args: argparse.Namespace,
    *,
    models_catalog: Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    onboarding_profiles: Mapping[str, Any] | None,
) -> int:
    """Invoke ``run_runtime_doctor``, print redacted JSON, and return 0 when any slot is ready."""
    json_mod = live_model_check("json")
    report = dict(
        _onboarding_mod.run_runtime_doctor(
            models_catalog,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=onboarding_profiles,
            preferred_secret_backend=args.secret_backend,
        )
    )
    if args.output:
        report["saved_output_path"] = _write_json_report(report, args.output)
    print(json_mod.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ready") or bool(report.get("ready_slots")) else 1


def _run_setup_cli(
    args: argparse.Namespace,
    *,
    models_catalog: Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    onboarding_profiles: Mapping[str, Any] | None,
) -> int:
    """Invoke ``run_guided_setup``, stream prompts to stderr, and print redacted JSON to stdout."""
    json_mod = live_model_check("json")
    report = dict(
        _onboarding_mod.run_guided_setup(
            models_catalog,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=onboarding_profiles,
            preferred_secret_backend=args.secret_backend,
            output_fn=lambda line: print(line, file=sys.stderr),
        )
    )
    if args.output:
        report["saved_output_path"] = _write_json_report(report, args.output)
    print(json_mod.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ready") else 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint printing structured redacted JSON output without mutating catalogs."""
    args = _build_arg_parser().parse_args(list(argv) if argv is not None else None)
    path_cls = live_model_check("Path")
    json_mod = live_model_check("json")
    models_catalog = _load_json_catalog(path_cls(args.models_catalog))
    cap_path = path_cls(args.model_capabilities)
    model_capabilities = _load_json_catalog(cap_path) if cap_path.is_file() else None
    prof_path = path_cls(args.onboarding_profiles)
    onboarding_profiles = _load_json_catalog(prof_path) if prof_path.is_file() else None
    if args.list_slots:
        slots = live_model_check("list_model_slots_by_capability")(
            models_catalog,
            workflow_role=args.role,
            runtime_class=args.runtime_class,
            provider_family=args.provider_family,
            model_capabilities=model_capabilities,
            onboarding_profiles=onboarding_profiles,
        )
        print(json_mod.dumps({"status": "ok", "slots": slots, "catalogs_mutated": False}, indent=2))
        return 0

    secrets_catalog = _load_json_catalog(path_cls(args.secrets_catalog))
    if args.doctor:
        return _run_doctor_cli(
            args,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=onboarding_profiles,
        )
    if args.setup:
        return _run_setup_cli(
            args,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=onboarding_profiles,
        )

    routers_path = path_cls(args.routers_catalog)
    routers_catalog = _load_json_catalog(routers_path) if routers_path.is_file() else None
    report = _dispatch_cli_execution(
        args,
        models_catalog=models_catalog,
        routers_catalog=routers_catalog,
        secrets_catalog=secrets_catalog,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
    )
    print(json_mod.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "ok" else 1
