"""Command-line entrypoint for ``python -m adapters.model_check``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from adapters import onboarding as _onboarding_mod

from .constants import (
    CLI_BOOL_FLAGS,
    CLI_CATALOG_PATH_FLAGS,
    CLI_STRING_FLAGS,
    DEFAULT_CHECKER_PROMPT,
)
from .loop_fallback import _apply_secret_backend_override
from .namespace import live_model_check
from .reports import (
    _load_json_catalog,
    _load_optional_json_catalog,
    _write_json_report,
    format_doctor_summary,
    format_model_check_summary,
)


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


def _build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for ``python -m adapters.model_check``."""
    desc = "Inspect cataloged model slots and run read-only drafter, checker, or gate-loop checks."
    parser = live_model_check("argparse").ArgumentParser(description=desc)
    for flag, help_text in CLI_BOOL_FLAGS:
        parser.add_argument(flag, action="store_true", help=help_text)
    parser.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")
    for flag, default, help_text in CLI_STRING_FLAGS:
        parser.add_argument(flag, default=default, help=help_text)
    parser.add_argument("--header", action="append", default=[], help="Extra header as KEY=VALUE.")
    parser.add_argument("--checker-header", action="append", default=[], help="Checker KEY=VALUE.")
    for flag, const_name in CLI_CATALOG_PATH_FLAGS:
        parser.add_argument(flag, default=str(live_model_check(const_name)))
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


def _resolve_active_secret_backend(
    preferred: str | None, secrets_catalog: Mapping[str, Any]
) -> str | None:
    """Validate optional ``--secret-backend`` against active ``catalogs/secrets.json`` entries."""
    clean = preferred.strip() if isinstance(preferred, str) else ""
    if not clean:
        return None
    raw = secrets_catalog.get("adapters")
    active = [
        str(entry["id"]).strip()
        for entry in (raw if isinstance(raw, list) else ())
        if isinstance(entry, Mapping)
        and str(entry.get("status", "")) == "active"
        and entry.get("id")
    ]
    if active and clean not in active:
        raise ValueError(f"secret backend {clean!r} is outside active catalog backends: {active}")
    return clean


def _apply_slot_secret_backend(
    slot_id: str | None,
    overrides: dict[str, Any],
    models_catalog: Mapping[str, Any],
    secret_backend: str | None,
) -> dict[str, Any]:
    """Rewrite slot ``secret_ref`` adapter segment via ``--secret-backend`` when unpinned."""
    if not slot_id or not secret_backend:
        return overrides
    updated = _apply_secret_backend_override(slot_id, overrides, models_catalog, secret_backend)
    return dict(updated) if isinstance(updated, Mapping) else overrides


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
    d_ovr = _build_role_overrides(
        endpoint=args.endpoint,
        upstream_model=args.upstream_model,
        secret_ref=args.secret_ref,
        user_agent=args.user_agent,
        raw_headers=args.header,
    )
    c_ovr = _build_role_overrides(
        endpoint=args.checker_endpoint,
        upstream_model=args.checker_upstream_model,
        secret_ref=args.checker_secret_ref,
        user_agent=args.checker_user_agent,
        raw_headers=args.checker_header,
    )
    shared: dict[str, Any] = {
        "models_catalog": models_catalog,
        "secrets_catalog": secrets_catalog,
        "model_capabilities": model_capabilities,
        "onboarding_profiles": onboarding_profiles,
        "probe_first": args.probe_first,
        "output_path": args.output,
    }
    if args.gate_loop:
        return dict(
            live_model_check("run_drafter_checker_gate_loop")(
                prompt,
                input_text,
                drafter_slot_id=args.slot,
                checker_slot_id=args.checker_slot,
                checker_prompt=args.checker_prompt or DEFAULT_CHECKER_PROMPT,
                harness_id=args.harness_id,
                step_name=args.step_name,
                goal=_build_cli_goal(args),
                routers_catalog=routers_catalog,
                drafter_overrides=d_ovr,
                checker_overrides=c_ovr,
                expect_step_decision=bool(args.expect_step_decision or args.expect_json),
                expect_audit_verdict=bool(args.expect_audit_verdict),
                allow_same_family=bool(getattr(args, "allow_same_family", False)),
                auto_probe=args.auto_probe,
                routing_feedback_path=args.routing_feedback,
                preferred_secret_backend=args.secret_backend,
                trajectory_log_path=args.trajectory_log,
                **shared,
            )
        )
    if not args.slot:
        raise SystemExit(
            "--slot is required unless --list-slots, --doctor, --setup, or --gate-loop is set"
        )
    backend = _resolve_active_secret_backend(args.secret_backend, secrets_catalog)
    d_ovr = _apply_slot_secret_backend(args.slot, d_ovr, models_catalog, backend)
    c_ovr = _apply_slot_secret_backend(args.checker_slot, c_ovr, models_catalog, backend)
    if args.checker_slot:
        return dict(
            live_model_check("run_drafter_and_checker")(
                args.slot,
                args.checker_slot,
                prompt,
                input_text,
                checker_prompt=args.checker_prompt or DEFAULT_CHECKER_PROMPT,
                drafter_overrides=d_ovr,
                checker_overrides=c_ovr,
                drafter_expect_json=args.expect_json,
                **shared,
            )
        )
    return dict(
        live_model_check("run_model_check")(
            args.slot,
            prompt,
            input_text,
            role=args.role or "drafter",
            endpoint_url_override=d_ovr["endpoint_url"],
            upstream_model_override=d_ovr["upstream_model"],
            secret_ref_override=d_ovr["secret_ref"],
            extra_headers=d_ovr["extra_headers"],
            user_agent=d_ovr["user_agent"],
            expect_json=args.expect_json,
            probe_only=args.probe_only,
            **shared,
        )
    )


def _run_doctor_cli(
    args: argparse.Namespace,
    *,
    models_catalog: Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    onboarding_profiles: Mapping[str, Any] | None,
) -> int:
    """Invoke ``run_runtime_doctor``, print a plain-English card or JSON, and return exit code."""
    json_mod = live_model_check("json")
    report = dict(
        _onboarding_mod.run_runtime_doctor(
            models_catalog,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=onboarding_profiles,
            preferred_secret_backend=args.secret_backend,
            refresh_models=bool(getattr(args, "refresh_models", False)),
            probe_watchlist=bool(getattr(args, "probe_watchlist", False)),
        )
    )
    if args.output:
        report["saved_output_path"] = _write_json_report(report, args.output)
    if getattr(args, "compute_cloud", False):
        import adapters.quota_parts.compute_cloud_bench as _ccb  # noqa: PLC0415

        _ccb.attach_compute_cloud_doctor_report(report, models_catalog)
    unlock_prov = str(getattr(args, "unlock_billing_provider", None) or "").strip()
    if unlock_prov:
        from adapters.quota_engine.compat_bridge import shared_quota_engine  # noqa: PLC0415

        report["billing_unlock"] = shared_quota_engine().clear_provider_tier_unavailable(
            unlock_prov
        )
        report["catalogs_mutated"] = False
    show_quota = bool(
        getattr(args, "quota", False) or getattr(args, "show_billing_gated", False) or unlock_prov
    )
    if show_quota:
        import adapters.quota_engine.report as _qrep  # noqa: PLC0415

        _qrep.attach_quota_doctor_report(
            report,
            models_catalog,
            secrets_catalog=secrets_catalog,
            preferred_secret_backend=args.secret_backend,
            no_prompt=bool(getattr(args, "no_prompt", False)),
        )
    if args.json_output:
        print(json_mod.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            format_doctor_summary(
                report,
                show_paused=bool(getattr(args, "show_paused", False)),
                show_watchlist=bool(getattr(args, "show_watchlist", False)),
                show_deferred=bool(getattr(args, "show_deferred", False)),
                show_discovered=bool(getattr(args, "show_discovered", False)),
                show_compute_cloud=bool(getattr(args, "compute_cloud", False)),
                show_quota=show_quota,
                show_billing_gated=bool(getattr(args, "show_billing_gated", False)),
            )
        )
    return 0 if report.get("ready") or bool(report.get("ready_slots")) else 1


def _run_setup_cli(
    args: argparse.Namespace,
    *,
    models_catalog: Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    onboarding_profiles: Mapping[str, Any] | None,
) -> int:
    """Invoke ``run_guided_setup``, stream prompts to stderr, and print redacted JSON to stdout."""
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
    print(live_model_check("json").dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ready") else 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint printing structured redacted output without mutating catalogs."""
    args = _build_arg_parser().parse_args(list(argv) if argv is not None else None)
    path_cls, json_mod = live_model_check("Path"), live_model_check("json")
    models_catalog = _load_json_catalog(path_cls(args.models_catalog))
    model_capabilities = _load_optional_json_catalog(path_cls(args.model_capabilities))
    onboarding_profiles = _load_optional_json_catalog(path_cls(args.onboarding_profiles))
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
    if args.doctor or args.setup:
        fn = _run_doctor_cli if args.doctor else _run_setup_cli
        return fn(
            args,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=onboarding_profiles,
        )
    routers_catalog = _load_optional_json_catalog(path_cls(args.routers_catalog))
    report = _dispatch_cli_execution(
        args,
        models_catalog=models_catalog,
        routers_catalog=routers_catalog,
        secrets_catalog=secrets_catalog,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
    )
    if args.json_output:
        print(json_mod.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_model_check_summary(report, verbose=bool(getattr(args, "verbose", False))))
    return 0 if report["status"] == "ok" else 1
