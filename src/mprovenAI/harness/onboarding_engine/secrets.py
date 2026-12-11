"""Opaque secret-reference construction from cataloged adapter defaults."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import validate_secret_ref
from mprovenAI.harness.onboarding_engine.support import (
    _load_onboarding_profiles_index,
    _load_secrets_adapters,
)


def _extract_adapter_setup_steps(
    adapter_entry: Mapping[str, Any],
    *,
    base_dir: Path = Path("."),
) -> list[str]:
    """Extract affirmative setup steps from centralized onboarding profiles or inline entry."""
    guidance: Mapping[str, Any] | None = None
    raw_inline = adapter_entry.get("onboarding_guidance")
    if isinstance(raw_inline, Mapping):
        guidance = raw_inline
    else:
        adapter_id = str(adapter_entry.get("id", "")).strip()
        if adapter_id:
            guidance = _load_onboarding_profiles_index(base_dir).get(("secrets.json", adapter_id))
    raw_steps = guidance.get("setup_steps", []) if isinstance(guidance, Mapping) else []
    return [str(step).strip() for step in raw_steps if isinstance(step, str) and step.strip()]


def _check_secret_target_envs(
    adapter_id: str,
    adapter_entry: Mapping[str, Any],
    envs: Sequence[str],
) -> list[str]:
    """Return errors for target environments excluded by ``adapter_entry``."""
    allowed = adapter_entry.get("allowed_environments", [])
    if not isinstance(allowed, list) or not allowed:
        return []
    return [
        f"secret adapter {adapter_id!r} excludes environment {env_name!r}"
        for env_name in envs
        if env_name not in allowed
    ]


def _build_secret_setup_from_inputs(
    preset: Mapping[str, Any],
    resolved_inputs: Mapping[str, Any],
    *,
    target_environments: Sequence[str] | None,
    base_dir: Path,
) -> tuple[str | None, dict[str, Any] | None, list[str], list[str]]:
    """Construct validated opaque ``secret://`` URI, ``secret_setup`` dict, and setup steps."""
    if not preset.get("requires_secret_ref"):
        return None, None, [], []

    defaults = preset.get("secret_setup_defaults") or {}
    adapter_id = str(
        resolved_inputs.get("secret_adapter_id", defaults.get("default_adapter_id", ""))
    ).strip()
    scope = str(resolved_inputs.get("secret_scope", defaults.get("default_scope", ""))).strip()
    key_name = str(resolved_inputs.get("secret_key_name", "")).strip()
    secret_ref = f"secret://{adapter_id}/{scope}/{key_name}"
    parsed_adapter, ref_err = validate_secret_ref(secret_ref)
    if ref_err is not None or parsed_adapter is None:
        return None, None, [], [f"invalid logical secret reference components: {ref_err}"]

    adapters, sec_errs = _load_secrets_adapters(base_dir)
    if sec_errs:
        return None, None, [], sec_errs
    adapter_entry = adapters.get(parsed_adapter)
    if adapter_entry is None:
        return (
            None,
            None,
            [],
            [
                f"secret_adapter_id {parsed_adapter!r} absent from catalogs/secrets.json "
                f"(choose one of: {sorted(adapters)})"
            ],
        )

    raw_envs = (
        target_environments
        if target_environments is not None
        else defaults.get("target_environments", ["local"])
    )
    envs = [str(e).strip() for e in raw_envs if str(e).strip()]
    env_errors = _check_secret_target_envs(parsed_adapter, adapter_entry, envs)
    setup_steps = _extract_adapter_setup_steps(adapter_entry, base_dir=base_dir)
    secret_setup = {
        "secret_ref": secret_ref,
        "adapter_id": parsed_adapter,
        "target_environments": envs,
        "external_store_confirmed": True,
        "redaction_verified": True,
    }
    return secret_ref, secret_setup, setup_steps, env_errors
