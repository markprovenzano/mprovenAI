"""Command-line entrypoint for ``python -m adapters.model_check``."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from .namespace import live_model_check
from .reports import _load_json_catalog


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
    parser = live_model_check("argparse").ArgumentParser(
        description=(
            "Inspect cataloged model slots and run read-only drafter or mismatch-checker prompts."
        )
    )
    parser.add_argument("--list-slots", action="store_true", help="List catalog slots and labels.")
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
    parser.add_argument("--endpoint", help="Optional endpoint_url override.")
    parser.add_argument("--upstream-model", help="Optional upstream_model override.")
    parser.add_argument("--secret-ref", help="Optional secret:// reference override.")
    parser.add_argument("--user-agent", help="Optional HTTP User-Agent override.")
    parser.add_argument("--header", action="append", default=[], help="Extra header as KEY=VALUE.")
    parser.add_argument("--expect-json", action="store_true", help="Request JSON object output.")
    parser.add_argument("--probe-first", action="store_true", help="Run GET probe before chat.")
    parser.add_argument("--probe-only", action="store_true", help="Run GET probe only.")
    parser.add_argument("--output", help="Optional output JSON report path outside catalogs/.")
    parser.add_argument(
        "--models-catalog",
        default=str(live_model_check("DEFAULT_MODELS_CATALOG_PATH")),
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
    return parser


def _resolve_text_arg(inline_text: str, file_path: str | None) -> str:
    """Resolve inline CLI text or read UTF-8 content from ``file_path``."""
    if file_path:
        return live_model_check("Path")(file_path).read_text(encoding="utf-8")
    return inline_text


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
    if not args.slot:
        raise SystemExit("--slot is required unless --list-slots is set")

    secrets_catalog = _load_json_catalog(path_cls(args.secrets_catalog))
    prompt = _resolve_text_arg(args.prompt, args.prompt_file)
    input_text = _resolve_text_arg(args.input_text, args.input_file)
    extra_headers = _parse_header_pairs(args.header) if args.header else None
    effective_role = args.role or "drafter"
    if args.checker_slot:
        report = live_model_check("run_drafter_and_checker")(
            args.slot,
            args.checker_slot,
            prompt,
            input_text,
            checker_prompt=(
                args.checker_prompt
                or "Inspect the draft against the prompt and input text and list any mismatches."
            ),
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            model_capabilities=model_capabilities,
            onboarding_profiles=onboarding_profiles,
            drafter_overrides={
                "endpoint_url": args.endpoint,
                "upstream_model": args.upstream_model,
                "secret_ref": args.secret_ref,
                "extra_headers": extra_headers,
                "user_agent": args.user_agent,
            },
            probe_first=args.probe_first,
            output_path=args.output,
        )
    else:
        report = live_model_check("run_model_check")(
            args.slot,
            prompt,
            input_text,
            role=effective_role,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            model_capabilities=model_capabilities,
            onboarding_profiles=onboarding_profiles,
            endpoint_url_override=args.endpoint,
            upstream_model_override=args.upstream_model,
            secret_ref_override=args.secret_ref,
            extra_headers=extra_headers,
            user_agent=args.user_agent,
            expect_json=args.expect_json,
            probe_first=args.probe_first,
            probe_only=args.probe_only,
            output_path=args.output,
        )
    print(json_mod.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "ok" else 1
