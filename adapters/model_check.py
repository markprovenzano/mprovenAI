"""Lightweight inspectable model-check CLI and helper for drafter vs. mismatch-checker runs.

Lives strictly under ``adapters/`` outside ``src/mprovenAI/`` and operates read-only over
``catalogs/models.json`` and ``catalogs/secrets.json`` with zero mutations to active catalogs
or external staging stores. Sends a prompt and optional input text to any cataloged model
slot (local Ollama, NVIDIA NIM, Groq, or other OpenAI-compatible slots), prints or saves
a redacted structured JSON report, and supports optional side-by-side drafter + checker runs.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import (
    DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH,
    DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
    REDACTED_SECRET_PLACEHOLDER,
    AdapterTransportError,
    ModelInvocationRequest,
    SecretResolver,
    build_model_request_from_catalog,
)
from adapters.onboarding import (
    list_model_slots_by_capability,
    resolve_model_slot_profile,
)
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import (
    _SECRET_LIKE_RE,
    HTTP_OK_MAX,
    HTTP_OK_MIN,
    TOKENS_PER_MILLION,
    GenericCatalogModelAdapter,
    HttpProbeCallable,
    HttpTransportCallable,
    _extract_content_and_usage,
    _redact_raw_excerpt,
    _strip_json_fence,
    classify_http_status_error,
    urllib_http_transport,
)

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")
DEFAULT_SECRETS_CATALOG_PATH = Path("catalogs/secrets.json")
MAX_MODEL_CHECK_OUTPUT_CHARS = 20_000

DEFAULT_ROLE_SYSTEM_INSTRUCTIONS: dict[str, str] = {
    "drafter": (
        "Produce a clear, concise, positively framed draft strictly grounded in the supplied input."
    ),
    "mismatch_checker": (
        "Compare the supplied draft against the requirements and input text; report concrete "
        "mismatches, omissions, or confirmation clearly and concisely."
    ),
}


def _load_json_catalog(path: Path) -> dict[str, Any]:
    """Read a JSON catalog mapping from disk without mutating it."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"expected JSON object at root of {path}")
    return data


def _redact_model_text(text: str, *, max_chars: int = MAX_MODEL_CHECK_OUTPUT_CHARS) -> str:
    """Redact secret-like patterns from output text while preserving readable length."""
    redacted = _SECRET_LIKE_RE.sub(REDACTED_SECRET_PLACEHOLDER, text)
    if len(redacted) <= max_chars:
        return redacted
    return f"{redacted[:max_chars]}..."


def _ensure_safe_output_path(output_path: Path | str, *, catalogs_dir: Path | None = None) -> Path:
    """Resolve ``output_path`` and block accidental writes inside ``catalogs/``."""
    target = Path(output_path).resolve()
    protected = (catalogs_dir or Path("catalogs")).resolve()
    if target == protected or protected in target.parents:
        raise ValueError(
            f"output_path {str(output_path)!r} resides inside protected catalogs directory; "
            "write structured model-check reports outside catalogs/."
        )
    return target


def _write_json_report(
    report: Mapping[str, Any],
    output_path: Path | str | None,
) -> str | None:
    """Persist a redacted structured report outside ``catalogs/`` when ``output_path`` is set."""
    if output_path is None:
        return None
    safe_path = _ensure_safe_output_path(output_path)
    safe_path.parent.mkdir(parents=True, exist_ok=True)
    safe_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(safe_path)


def _compose_user_message(prompt: str, input_text: str) -> str:
    """Combine operator prompt and optional input text cleanly."""
    clean_prompt = prompt.strip()
    clean_input = input_text.strip()
    if clean_prompt and clean_input:
        return f"{clean_prompt}\n\nInput:\n{clean_input}"
    return clean_prompt or clean_input


def _try_parse_json_object(text: str) -> dict[str, Any] | None:
    """Parse ``text`` as a JSON object when possible, returning None for natural text."""
    cleaned = _strip_json_fence(text)
    if not cleaned.startswith("{"):
        return None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _build_check_payload(
    request: ModelInvocationRequest,
    *,
    system_text: str,
    user_message: str,
    expect_json: bool,
) -> dict[str, Any]:
    """Build an OpenAI-compatible chat payload for free-form or JSON model checks."""
    payload: dict[str, Any] = {
        "model": request.effective_model_name,
        "messages": [
            {"role": "system", "content": system_text},
            {"role": "user", "content": user_message},
        ],
        "temperature": request.temperature,
        "top_p": request.top_p,
        "max_tokens": request.max_output_tokens,
    }
    if request.stop_sequences:
        payload["stop"] = list(request.stop_sequences)
    if expect_json:
        payload["response_format"] = {"type": "json_object"}
    return payload


def _estimate_cost(request: ModelInvocationRequest, in_tokens: int, out_tokens: int) -> float:
    """Compute estimated USD spend from catalog rates on ``request``."""
    cost = (
        in_tokens * max(0.0, request.cost_per_1m_input)
        + out_tokens * max(0.0, request.cost_per_1m_output)
    ) / TOKENS_PER_MILLION
    return round(cost, 8)


def _base_report(
    slot: Mapping[str, Any],
    *,
    role: str,
    probe: Mapping[str, Any] | None,
    request_url: str | None,
) -> dict[str, Any]:
    """Build the common metadata envelope for a structured model-check report."""
    labels = slot.get("capability_labels")
    return {
        "status": "ok",
        "role": role,
        "model_id": str(slot.get("model_id", "")),
        "provider": str(slot.get("provider", "")),
        "adapter_type": str(slot.get("adapter_type", "")),
        "upstream_model": slot.get("upstream_model"),
        "endpoint_url": slot.get("endpoint_url"),
        "request_url": request_url,
        "delegation_tier": slot.get("delegation_tier"),
        "capability_labels": dict(labels) if isinstance(labels, Mapping) else {},
        "probe": dict(probe) if isinstance(probe, Mapping) else None,
        "output_text": "",
        "parsed_json": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 0,
        "estimated_cost_usd": 0.0,
        "error": None,
        "guidance": "",
        "saved_output_path": None,
        "catalogs_mutated": False,
    }


def _finalize_error_report(  # noqa: PLR0913
    report: dict[str, Any],
    *,
    message: str,
    guidance: str,
    failure_id: str = "model_unavailable",
    status_code: int | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Populate redacted error details and optionally persist the report."""
    report["status"] = "error"
    report["error"] = {
        "failure_id": failure_id,
        "status_code": status_code,
        "detail": _redact_raw_excerpt(message),
    }
    report["guidance"] = _redact_raw_excerpt(guidance)
    report["saved_output_path"] = _write_json_report(report, output_path)
    return report


def _decode_check_response(
    raw_body: str,
    *,
    expect_json: bool,
) -> tuple[str, dict[str, Any] | None, int, int, str | None]:
    """Extract redacted output text, optional parsed JSON, and token usage from HTTP JSON."""
    try:
        envelope = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        return "", None, 0, 0, f"model response body is invalid JSON: {exc}"
    if not isinstance(envelope, Mapping):
        return "", None, 0, 0, "model response envelope must be a JSON object"
    content, in_tokens, out_tokens = _extract_content_and_usage(envelope)
    text = (
        json.dumps(content, sort_keys=True) if isinstance(content, Mapping | list) else str(content)
    )
    redacted_text = _redact_model_text(text)
    parsed_json = _try_parse_json_object(redacted_text)
    if expect_json and parsed_json is None:
        return (
            redacted_text,
            None,
            in_tokens,
            out_tokens,
            "expected a JSON object in model output when expect_json=True",
        )
    return redacted_text, parsed_json, in_tokens, out_tokens, None


def _execute_http_check(
    adapter: GenericCatalogModelAdapter,
    request: ModelInvocationRequest,
    *,
    payload: Mapping[str, Any],
    secret_resolver: SecretResolver,
    http_transport: HttpTransportCallable | None,
) -> tuple[str, int, str | None, str | None, int | None]:
    """Send the OpenAI-compatible chat POST request and return body, latency, or error."""
    transport_fn = urllib_http_transport if http_transport is None else http_transport
    try:
        url = adapter.build_request_url(request)
        headers = adapter.build_request_headers(request, secret_resolver=secret_resolver)
        encoded = json.dumps(dict(payload), sort_keys=True).encode("utf-8")
        http_resp = transport_fn(url, headers, encoded, request.timeout_seconds)
    except AdapterTransportError as exc:
        return "", 0, str(exc), exc.plain_english_guidance or str(exc), exc.status_code
    except (TimeoutError, ConnectionError, OSError, PermissionError, KeyError, ValueError) as exc:
        return (
            "",
            0,
            str(exc),
            (
                f"Model check failed for slot {request.model_id!r}. Verify endpoint_url, "
                "user_agent/default_headers, and external secret:// setup in catalogs/secrets.json."
            ),
            None,
        )
    if not (HTTP_OK_MIN <= http_resp.status_code <= HTTP_OK_MAX):
        err = classify_http_status_error(
            http_resp.status_code,
            model_id=request.model_id,
            safe_detail=_redact_raw_excerpt(http_resp.body),
        )
        return "", http_resp.latency_ms, str(err), err.plain_english_guidance, err.status_code
    return http_resp.body, http_resp.latency_ms, None, None, None


def _run_optional_probe(  # noqa: PLR0913
    adapter: GenericCatalogModelAdapter,
    slot: Mapping[str, Any],
    *,
    role: str,
    secret_resolver: SecretResolver,
    environment: str,
    extra_headers: Mapping[str, str] | None,
    user_agent: str | None,
    probe_transport: HttpProbeCallable | None,
    probe_only: bool,
    output_path: Path | str | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Run an opt-in GET probe and return ``(probe_result, early_return_report_or_none)``."""
    probe_result = adapter.probe_endpoint_reachability(
        slot,
        secret_resolver=secret_resolver,
        environment=environment,
        extra_headers=extra_headers,
        user_agent=user_agent,
        probe_transport=probe_transport,
    )
    if not probe_only and probe_result["reachable"]:
        return probe_result, None
    report = _base_report(slot, role=role, probe=probe_result, request_url=None)
    if not probe_result["reachable"]:
        err_report = _finalize_error_report(
            report,
            message=str(probe_result.get("error") or "endpoint probe failed"),
            guidance=str(probe_result.get("guidance") or "Verify endpoint configuration."),
            status_code=probe_result.get("status_code"),
            output_path=output_path,
        )
        return probe_result, err_report
    report["guidance"] = str(probe_result.get("guidance", ""))
    report["saved_output_path"] = _write_json_report(report, output_path)
    return probe_result, report


def _resolve_check_dependencies(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    secrets_catalog: Mapping[str, Any] | None,
    secret_resolver: SecretResolver | None,
) -> tuple[Mapping[str, Any] | Sequence[Mapping[str, Any]], Mapping[str, Any], SecretResolver]:
    """Load default catalogs read-only and initialize the default secret resolver registry."""
    loaded_models = (
        models_catalog
        if models_catalog is not None
        else _load_json_catalog(DEFAULT_MODELS_CATALOG_PATH)
    )
    loaded_secrets = (
        secrets_catalog
        if secrets_catalog is not None
        else _load_json_catalog(DEFAULT_SECRETS_CATALOG_PATH)
    )
    active_resolver: SecretResolver = (
        secret_resolver
        if secret_resolver is not None
        else build_default_secret_resolver_registry(secrets_catalog=loaded_secrets)
    )
    return loaded_models, loaded_secrets, active_resolver


def _resolve_system_text(role: str, system_instruction: str | None) -> str:
    """Resolve explicit system instruction or affirmative default for ``role``."""
    if isinstance(system_instruction, str) and system_instruction.strip():
        return system_instruction.strip()
    return DEFAULT_ROLE_SYSTEM_INSTRUCTIONS.get(role, DEFAULT_ROLE_SYSTEM_INSTRUCTIONS["drafter"])


def run_model_check(  # noqa: PLR0913
    slot_id: str,
    prompt: str,
    input_text: str = "",
    *,
    role: str = "drafter",
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secret_resolver: SecretResolver | None = None,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
    secret_ref_override: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    user_agent: str | None = None,
    system_instruction: str | None = None,
    expect_json: bool = False,
    probe_first: bool = False,
    probe_only: bool = False,
    output_path: Path | str | None = None,
    http_transport: HttpTransportCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    environment: str = "local",
) -> dict[str, Any]:
    """Send a prompt + input text to one cataloged model slot and return a redacted report."""
    loaded_models, _loaded_secrets, active_resolver = _resolve_check_dependencies(
        models_catalog, secrets_catalog, secret_resolver
    )
    slot = resolve_model_slot_profile(
        loaded_models,
        slot_id,
        endpoint_url_override=endpoint_url_override,
        upstream_model_override=upstream_model_override,
        secret_ref_override=secret_ref_override,
        extra_headers=extra_headers,
        user_agent=user_agent,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
    )
    adapter = GenericCatalogModelAdapter.for_catalog_models(
        loaded_models,
        http_transport=http_transport,
        http_probe=probe_transport,
    )

    probe_result: dict[str, Any] | None = None
    if probe_first or probe_only:
        probe_result, early_report = _run_optional_probe(
            adapter,
            slot,
            role=role,
            secret_resolver=active_resolver,
            environment=environment,
            extra_headers=extra_headers,
            user_agent=user_agent,
            probe_transport=probe_transport,
            probe_only=probe_only,
            output_path=output_path,
        )
        if early_report is not None:
            return early_report

    user_message = _compose_user_message(prompt, input_text)
    if not user_message:
        report = _base_report(slot, role=role, probe=probe_result, request_url=None)
        return _finalize_error_report(
            report,
            message="prompt or input_text is required for model check execution",
            guidance="Provide --prompt or --input-text when invoking a model slot.",
            failure_id="invalid_input",
            output_path=output_path,
        )

    system_text = _resolve_system_text(role, system_instruction)
    try:
        request = build_model_request_from_catalog(
            slot,
            {"role": role, "prompt": prompt},
            environment=environment,
            system_instruction=system_text,
            extra_headers=extra_headers,
        )
        request_url = adapter.build_request_url(request)
    except (ValueError, PermissionError) as exc:
        report = _base_report(slot, role=role, probe=probe_result, request_url=None)
        return _finalize_error_report(
            report,
            message=str(exc),
            guidance="Verify endpoint_url, secret_ref, and catalog slot configuration.",
            output_path=output_path,
        )

    report = _base_report(slot, role=role, probe=probe_result, request_url=request_url)
    payload = _build_check_payload(
        request,
        system_text=system_text,
        user_message=user_message,
        expect_json=expect_json,
    )
    raw_body, latency_ms, err_msg, err_guidance, status_code = _execute_http_check(
        adapter,
        request,
        payload=payload,
        secret_resolver=active_resolver,
        http_transport=http_transport,
    )
    report["latency_ms"] = latency_ms
    if err_msg is not None:
        return _finalize_error_report(
            report,
            message=err_msg,
            guidance=err_guidance or err_msg,
            status_code=status_code,
            output_path=output_path,
        )

    output_text, parsed_json, in_tokens, out_tokens, parse_err = _decode_check_response(
        raw_body,
        expect_json=expect_json,
    )
    report["output_text"] = output_text
    report["parsed_json"] = parsed_json
    report["input_tokens"] = in_tokens
    report["output_tokens"] = out_tokens
    report["estimated_cost_usd"] = _estimate_cost(request, in_tokens, out_tokens)
    if parse_err is not None:
        return _finalize_error_report(
            report,
            message=parse_err,
            guidance="Review output_text or run without --expect-json for free-form inspection.",
            failure_id="invalid_response",
            output_path=output_path,
        )

    report["guidance"] = (
        f"Role {role!r} completed cleanly on slot {slot_id!r} "
        f"({request.effective_model_name}) in {latency_ms}ms."
    )
    report["saved_output_path"] = _write_json_report(report, output_path)
    return report


def run_drafter_and_checker(  # noqa: PLR0913
    drafter_slot_id: str,
    checker_slot_id: str,
    prompt: str,
    input_text: str = "",
    *,
    checker_prompt: str = (
        "Inspect the draft against the prompt and input text and identify any mismatches."
    ),
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secret_resolver: SecretResolver | None = None,
    drafter_overrides: Mapping[str, Any] | None = None,
    checker_overrides: Mapping[str, Any] | None = None,
    probe_first: bool = False,
    output_path: Path | str | None = None,
    http_transport: HttpTransportCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    environment: str = "local",
) -> dict[str, Any]:
    """Run one drafter slot followed by one mismatch-checker slot and emit a combined report."""
    d_ovr = dict(drafter_overrides) if isinstance(drafter_overrides, Mapping) else {}
    c_ovr = dict(checker_overrides) if isinstance(checker_overrides, Mapping) else {}
    drafter = run_model_check(
        drafter_slot_id,
        prompt,
        input_text,
        role="drafter",
        models_catalog=models_catalog,
        secrets_catalog=secrets_catalog,
        model_capabilities=model_capabilities,
        onboarding_profiles=onboarding_profiles,
        secret_resolver=secret_resolver,
        endpoint_url_override=d_ovr.get("endpoint_url"),
        upstream_model_override=d_ovr.get("upstream_model"),
        secret_ref_override=d_ovr.get("secret_ref"),
        extra_headers=d_ovr.get("extra_headers"),
        user_agent=d_ovr.get("user_agent"),
        probe_first=probe_first,
        http_transport=http_transport,
        probe_transport=probe_transport,
        environment=environment,
    )
    checker_result: dict[str, Any] | None = None
    if drafter["status"] == "ok":
        checker_input = (
            f"Original prompt:\n{prompt.strip()}\n\n"
            f"Original input:\n{input_text.strip()}\n\n"
            f"Draft output ({drafter['model_id']} / {drafter['upstream_model']}):\n"
            f"{drafter['output_text']}"
        )
        checker_result = run_model_check(
            checker_slot_id,
            checker_prompt,
            checker_input,
            role="mismatch_checker",
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            model_capabilities=model_capabilities,
            onboarding_profiles=onboarding_profiles,
            secret_resolver=secret_resolver,
            endpoint_url_override=c_ovr.get("endpoint_url"),
            upstream_model_override=c_ovr.get("upstream_model"),
            secret_ref_override=c_ovr.get("secret_ref"),
            extra_headers=c_ovr.get("extra_headers"),
            user_agent=c_ovr.get("user_agent"),
            probe_first=probe_first,
            http_transport=http_transport,
            probe_transport=probe_transport,
            environment=environment,
        )
    overall = (
        "ok"
        if drafter["status"] == "ok"
        and checker_result is not None
        and checker_result["status"] == "ok"
        else "error"
    )
    combined: dict[str, Any] = {
        "status": overall,
        "drafter": drafter,
        "mismatch_checker": checker_result,
        "catalogs_mutated": False,
        "saved_output_path": None,
    }
    combined["saved_output_path"] = _write_json_report(combined, output_path)
    return combined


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
    parser = argparse.ArgumentParser(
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
    parser.add_argument("--models-catalog", default=str(DEFAULT_MODELS_CATALOG_PATH))
    parser.add_argument("--secrets-catalog", default=str(DEFAULT_SECRETS_CATALOG_PATH))
    parser.add_argument(
        "--model-capabilities",
        default=str(DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH),
    )
    parser.add_argument(
        "--onboarding-profiles",
        default=str(DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH),
    )
    return parser


def _resolve_text_arg(inline_text: str, file_path: str | None) -> str:
    """Resolve inline CLI text or read UTF-8 content from ``file_path``."""
    if file_path:
        return Path(file_path).read_text(encoding="utf-8")
    return inline_text


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint printing structured redacted JSON output without mutating catalogs."""
    args = _build_arg_parser().parse_args(list(argv) if argv is not None else None)
    models_catalog = _load_json_catalog(Path(args.models_catalog))
    cap_path = Path(args.model_capabilities)
    model_capabilities = _load_json_catalog(cap_path) if cap_path.is_file() else None
    prof_path = Path(args.onboarding_profiles)
    onboarding_profiles = _load_json_catalog(prof_path) if prof_path.is_file() else None
    if args.list_slots:
        slots = list_model_slots_by_capability(
            models_catalog,
            workflow_role=args.role,
            runtime_class=args.runtime_class,
            provider_family=args.provider_family,
            model_capabilities=model_capabilities,
            onboarding_profiles=onboarding_profiles,
        )
        print(json.dumps({"status": "ok", "slots": slots, "catalogs_mutated": False}, indent=2))
        return 0
    if not args.slot:
        raise SystemExit("--slot is required unless --list-slots is set")

    secrets_catalog = _load_json_catalog(Path(args.secrets_catalog))
    prompt = _resolve_text_arg(args.prompt, args.prompt_file)
    input_text = _resolve_text_arg(args.input_text, args.input_file)
    extra_headers = _parse_header_pairs(args.header) if args.header else None
    effective_role = args.role or "drafter"
    if args.checker_slot:
        report = run_drafter_and_checker(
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
        report = run_model_check(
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
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
