"""Drafter followed by mismatch-checker model-check runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver
from adapters.transport import HttpProbeCallable, HttpTransportCallable

from .namespace import live_model_check
from .reports import _write_json_report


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
    drafter_expect_json: bool = False,
    checker_expect_json: bool = False,
    drafter_system_instruction: str | None = None,
    checker_system_instruction: str | None = None,
    probe_first: bool = False,
    output_path: Path | str | None = None,
    http_transport: HttpTransportCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    environment: str = "local",
) -> dict[str, Any]:
    """Run one drafter slot followed by one mismatch-checker slot and emit a combined report."""
    d_ovr = dict(drafter_overrides) if isinstance(drafter_overrides, Mapping) else {}
    c_ovr = dict(checker_overrides) if isinstance(checker_overrides, Mapping) else {}
    run_check = live_model_check("run_model_check")
    drafter = run_check(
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
        system_instruction=drafter_system_instruction,
        expect_json=drafter_expect_json,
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
        checker_result = run_check(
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
            system_instruction=checker_system_instruction,
            expect_json=checker_expect_json,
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
