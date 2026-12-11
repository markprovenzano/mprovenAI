"""Plain-English onboarding guide rendering for a catalog preset."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .namespace import live_onboarding


def build_non_technical_onboarding_guide(
    preset: Mapping[str, Any],
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Format a clear, plain-English onboarding guide for a catalog preset."""
    questions: list[dict[str, Any]] = []
    for spec in preset.get("required_user_inputs", []):
        if not isinstance(spec, Mapping):
            continue
        questions.append(
            {
                "field_name": str(spec.get("field_name", "")),
                "label": str(spec.get("label", "")),
                "hint": str(spec.get("prompt_hint", "")),
                "example": str(spec.get("example", "")),
                "required": bool(spec.get("required", True)),
            }
        )

    secret_options = (
        live_onboarding("list_secret_backend_options")(secrets_catalog)
        if preset.get("requires_secret_ref")
        else []
    )
    payload_template = preset.get("payload_template", {})
    is_ollama_preset = str(preset.get("preset_id", "")) == "local_ollama_model" or (
        isinstance(payload_template, Mapping)
        and str(payload_template.get("adapter_type", "")) == "ollama"
    )
    readiness_prompt = (
        "Check whether Ollama is installed and running locally ahead of saving; if Ollama is "
        "absent or offline, choose local_openai_compatible_model or cloud_routed_model instead."
        if is_ollama_preset
        else None
    )

    return {
        "preset_id": str(preset.get("preset_id", "")),
        "title": str(preset.get("title", "")),
        "summary": str(preset.get("summary", "")),
        "target_catalog": str(preset.get("target_catalog", "")),
        "verification_profile_id": str(preset.get("verification_profile_id", "")),
        "steps": [str(step) for step in preset.get("plain_english_steps", [])],
        "questions": questions,
        "secret_store_options": secret_options,
        "readiness_prompt": readiness_prompt,
        "safety_guarantees": [
            (
                "Raw API keys and credentials remain strictly in your chosen external store "
                "outside Git."
            ),
            (
                "Every candidate entry starts as planned and passes deterministic schema and "
                "redaction checks."
            ),
        ],
    }
