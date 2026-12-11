"""Guided secret-reference construction and redacted setup validation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .catalog_maps import _extract_catalog_setup_steps
from .namespace import live_contract
from .secrets import _index_secret_catalog_entries
from .types import (
    REDACTED_SECRET_PLACEHOLDER,
    SECRET_REF_SCHEME,
    ParsedSecretRef,
    SecretResolver,
    SecretValue,
)


@dataclass(frozen=True)
class SecretSetupCheckResult:
    """Redacted guided setup validation result for a ``secret://`` reference."""

    ready: bool
    secret_ref: str | None
    adapter_id: str | None
    environment: str
    resolved: bool
    errors: tuple[str, ...] = ()
    setup_steps: tuple[str, ...] = ()
    guidance: str = ""


def build_guided_secret_ref(
    adapter_id: str,
    scope: str,
    key_name: str,
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
) -> str:
    """Construct and validate a canonical opaque ``secret://`` URI against ``secrets.json``."""
    candidate = f"{SECRET_REF_SCHEME}{adapter_id.strip()}/{scope.strip()}/{key_name.strip()}"
    parsed = live_contract("parse_secret_ref")(candidate)
    catalog_entries = _index_secret_catalog_entries(secrets_catalog)
    if catalog_entries and parsed.adapter_id not in catalog_entries:
        raise ValueError(f"secret adapter {parsed.adapter_id!r} absent from catalogs/secrets.json")
    return parsed.raw_ref


def _check_resolver_for_secret_ref(
    parsed: ParsedSecretRef,
    secret_resolver: SecretResolver | None,
    environment: str,
) -> str | None:
    """Return a redacted readiness issue when ``secret_resolver`` cannot serve ``parsed``."""
    if secret_resolver is None:
        return f"secret_resolver unconfigured for {parsed.raw_ref}"
    check_fn = getattr(secret_resolver, "check_secret_ref", None)
    if callable(check_fn):
        raw_issue = check_fn(parsed.raw_ref, environment=environment)
        return str(raw_issue) if raw_issue else None
    if secret_resolver.adapter_id != parsed.adapter_id:
        return (
            f"secret_resolver adapter_id {secret_resolver.adapter_id!r} differs from "
            f"secret_ref adapter {parsed.adapter_id!r}"
        )
    if not secret_resolver.supports_environment(environment):
        return f"secret_resolver excludes environment {environment!r}"
    return None


def _lookup_hint_for_resolver(
    parsed: ParsedSecretRef,
    secret_resolver: SecretResolver,
) -> str | None:
    """Return a redacted non-secret lookup hint for ``parsed`` from a resolver or registry."""
    get_fn = getattr(secret_resolver, "get_resolver", None)
    target = get_fn(parsed.adapter_id) if callable(get_fn) else secret_resolver
    if target is None:
        return None
    env_fn = getattr(target, "expected_env_var", None)
    if callable(env_fn):
        return f"export {env_fn(parsed.raw_ref)} outside Git"
    item_fn = getattr(target, "expected_item_name", None)
    if callable(item_fn):
        return f"store Bitwarden item {item_fn(parsed.raw_ref)!r} and unlock bw"
    kr_fn = getattr(target, "expected_service_and_account", None)
    if callable(kr_fn):
        service, account = kr_fn(parsed.raw_ref)
        return f"save OS keyring entry ({service!r}, {account!r}) outside Git"
    return None


def _probe_secret_resolution(
    parsed: ParsedSecretRef,
    secret_resolver: SecretResolver,
    environment: str,
) -> tuple[bool, str | None]:
    """Probe secret resolution without ever returning or logging the raw credential."""
    try:
        resolved_val = secret_resolver.resolve(parsed.raw_ref, environment=environment)
    except (KeyError, PermissionError, ValueError, OSError) as exc:
        hint = _lookup_hint_for_resolver(parsed, secret_resolver)
        if hint is not None:
            return False, f"credential absent or locked ({type(exc).__name__}): {hint}"
        return False, f"secret resolution incomplete ({type(exc).__name__}): {parsed.raw_ref}"
    return isinstance(resolved_val, SecretValue), None


def _check_catalog_adapter_for_env(
    parsed: ParsedSecretRef,
    catalog_entries: Mapping[str, Mapping[str, Any]],
    environment: str,
) -> tuple[Mapping[str, Any] | None, list[str]]:
    """Verify ``parsed.adapter_id`` exists in ``catalog_entries`` and permits ``environment``."""
    entry = catalog_entries.get(parsed.adapter_id)
    if not catalog_entries:
        return None, []
    if entry is None:
        return None, [f"secret adapter {parsed.adapter_id!r} absent from catalogs/secrets.json"]
    allowed = entry.get("allowed_environments", [])
    if isinstance(allowed, list) and allowed and environment not in allowed:
        return entry, [f"secret adapter {parsed.adapter_id!r} excludes environment {environment!r}"]
    return entry, []


def validate_secret_ref_setup(  # noqa: PLR0913
    secret_ref: str | None,
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
    probe_resolve: bool = False,
) -> SecretSetupCheckResult:
    """Validate guided ``secret://`` setup and optional dry-run resolution with full redaction."""
    if secret_ref is None:
        return SecretSetupCheckResult(
            ready=True,
            secret_ref=None,
            adapter_id=None,
            environment=environment,
            resolved=False,
            guidance="Local unauthenticated slot requires zero external credentials.",
        )
    try:
        parsed = live_contract("parse_secret_ref")(secret_ref)
    except ValueError:
        return SecretSetupCheckResult(
            ready=False,
            secret_ref=REDACTED_SECRET_PLACEHOLDER,
            adapter_id=None,
            environment=environment,
            resolved=False,
            errors=(
                "secret_ref requires canonical 'secret://<adapter_id>/<scope>/<key_name>' URI "
                "syntax; keep raw credentials strictly in an external store outside Git",
            ),
            guidance=(
                "Replace raw keys or malformed strings with a logical secret:// URI from "
                "catalogs/secrets.json and store the credential strictly outside Git."
            ),
        )

    catalog_entries = _index_secret_catalog_entries(secrets_catalog)
    adapter_entry, errors = _check_catalog_adapter_for_env(parsed, catalog_entries, environment)
    setup_steps = _extract_catalog_setup_steps(
        adapter_entry,
        adapter_id=parsed.adapter_id,
        onboarding_profiles=onboarding_profiles,
    )
    resolver_issue = _check_resolver_for_secret_ref(parsed, secret_resolver, environment)
    if resolver_issue is not None:
        errors.append(resolver_issue)

    resolved = False
    if probe_resolve and not errors and secret_resolver is not None:
        resolved, probe_err = _probe_secret_resolution(parsed, secret_resolver, environment)
        if probe_err is not None:
            errors.append(probe_err)

    guidance = (
        f"Secret reference {parsed.raw_ref} validated cleanly for environment {environment!r}."
        if not errors
        else f"Complete external secret setup for {parsed.raw_ref}: {'; '.join(errors)}."
    )
    return SecretSetupCheckResult(
        ready=not errors,
        secret_ref=parsed.raw_ref,
        adapter_id=parsed.adapter_id,
        environment=environment,
        resolved=resolved,
        errors=tuple(errors),
        setup_steps=setup_steps,
        guidance=guidance,
    )
