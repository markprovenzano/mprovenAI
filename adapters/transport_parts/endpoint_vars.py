"""Runtime URL template interpolation and zero-leak scrubbing for ``endpoint_secret_vars``."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib import parse as urllib_parse

from adapters.contracts import (
    REDACTED_SECRET_PLACEHOLDER,
    SecretResolver,
    SecretValue,
    parse_secret_ref,
)

ENDPOINT_VAR_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SecretCheckFn = Callable[[Any, SecretResolver | None, str], list[str]]


def extract_endpoint_var_names(endpoint_url: Any) -> tuple[str, ...]:
    """Return ordered unique ``{var}`` placeholder names found in ``endpoint_url``."""
    if not isinstance(endpoint_url, str) or not endpoint_url.strip():
        return ()
    return tuple(dict.fromkeys(ENDPOINT_VAR_RE.findall(endpoint_url)))


def normalize_endpoint_secret_vars(raw: Any) -> dict[str, str]:
    """Normalize a mapping of endpoint template variable names to ``secret://`` strings."""
    if not isinstance(raw, Mapping):
        return {}
    normalized: dict[str, str] = {}
    for raw_key, raw_ref in raw.items():
        key = str(raw_key).strip()
        ref = str(raw_ref).strip() if isinstance(raw_ref, str) else ""
        if key and ref:
            normalized[key] = ref
    return normalized


def rewrite_endpoint_secret_vars_backend(
    endpoint_secret_vars: Mapping[str, str] | None,
    backend: str | None,
) -> dict[str, str] | None:
    """Rewrite adapter segments of ``endpoint_secret_vars`` URIs to ``backend`` when supplied."""
    cleaned = normalize_endpoint_secret_vars(endpoint_secret_vars)
    if not cleaned:
        return None
    target = backend.strip() if isinstance(backend, str) and backend.strip() else ""
    if not target:
        return cleaned
    rewritten: dict[str, str] = {}
    for var_name, raw_ref in cleaned.items():
        try:
            parsed = parse_secret_ref(raw_ref)
            rewritten[var_name] = f"secret://{target}/{parsed.scope}/{parsed.key_name}"
        except ValueError:
            rewritten[var_name] = raw_ref
    return rewritten


def _secret_ref_backend(raw_ref: Any) -> str | None:
    """Return the adapter segment of a valid ``secret://`` string, else ``None``."""
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        return None
    try:
        return parse_secret_ref(raw_ref.strip()).adapter_id
    except ValueError:
        return None


def _retarget_var_ref(raw_ref: str, original_backend: str | None, override_backend: str) -> str:
    """Point ``raw_ref`` at ``override_backend`` when it follows the slot's original backend."""
    try:
        parsed = parse_secret_ref(raw_ref)
    except ValueError:
        return raw_ref
    if original_backend is not None and parsed.adapter_id != original_backend:
        return raw_ref
    return f"secret://{override_backend}/{parsed.scope}/{parsed.key_name}"


def propagate_secret_ref_override_backend(
    effective: dict[str, Any], secret_ref_override: str | None
) -> None:
    """Carry a ``secret_ref_override`` backend onto matching ``endpoint_secret_vars`` in place.

    Call this before ``effective["secret_ref"]`` is overwritten so the slot's original
    backend stays observable. Entries on the original backend (or every entry when the
    slot declared no ``secret_ref``) move to the override backend; intentionally mixed
    entries on other backends stay untouched.
    """
    override_backend = _secret_ref_backend(secret_ref_override)
    vars_map = normalize_endpoint_secret_vars(effective.get("endpoint_secret_vars"))
    if override_backend is None or not vars_map:
        return
    original_backend = _secret_ref_backend(effective.get("secret_ref"))
    effective["endpoint_secret_vars"] = {
        name: _retarget_var_ref(ref, original_backend, override_backend)
        for name, ref in vars_map.items()
    }


def _check_one_endpoint_secret_var(
    var_name: str,
    secret_ref: str,
    *,
    secret_resolver: SecretResolver | None,
    environment: str,
    check_secret_fn: _SecretCheckFn | None,
) -> list[str]:
    prefix = f"endpoint_secret_vars[{var_name!r}]"
    if check_secret_fn is not None:
        return [
            f"{prefix}: {item}"
            for item in check_secret_fn(secret_ref, secret_resolver, environment)
        ]
    try:
        parsed = parse_secret_ref(secret_ref)
    except ValueError as exc:
        return [f"{prefix}: {exc}"]
    issue: str | None = None
    if secret_resolver is None:
        issue = f"secret_resolver required for {parsed.raw_ref}"
    else:
        check_fn = getattr(secret_resolver, "check_secret_ref", None)
        if callable(check_fn):
            raw_issue = check_fn(parsed.raw_ref, environment=environment)
            issue = str(raw_issue) if raw_issue else None
        elif secret_resolver.adapter_id != parsed.adapter_id:
            issue = (
                f"secret_resolver adapter_id {secret_resolver.adapter_id!r} "
                f"differs from {parsed.adapter_id!r}"
            )
        elif not secret_resolver.supports_environment(environment):
            issue = f"secret_resolver excludes environment {environment!r}"
    return [f"{prefix}: {issue}"] if issue else []


def check_endpoint_secret_vars_readiness(
    endpoint_url: Any,
    endpoint_secret_vars: Any,
    *,
    secret_resolver: SecretResolver | None,
    environment: str = "local",
    check_secret_fn: _SecretCheckFn | None = None,
) -> list[str]:
    """Verify every ``endpoint_url`` placeholder maps to a valid, resolvable ``secret://`` ref."""
    vars_map = normalize_endpoint_secret_vars(endpoint_secret_vars)
    issues = [
        f"endpoint_url placeholder {{{name}}} missing in endpoint_secret_vars"
        for name in extract_endpoint_var_names(endpoint_url)
        if name not in vars_map
    ]
    for var_name, secret_ref in sorted(vars_map.items()):
        issues.extend(
            _check_one_endpoint_secret_var(
                var_name,
                secret_ref,
                secret_resolver=secret_resolver,
                environment=environment,
                check_secret_fn=check_secret_fn,
            )
        )
    return issues


def _resolve_one_endpoint_secret(
    var_name: str,
    raw_ref: str,
    *,
    secret_resolver: SecretResolver,
    environment: str,
    candidate_backends: Sequence[str] = (),
) -> SecretValue:
    parsed = parse_secret_ref(raw_ref)
    refs_to_try = [parsed.raw_ref]
    for backend in candidate_backends:
        clean_b = str(backend).strip()
        if clean_b and clean_b != parsed.adapter_id:
            refs_to_try.append(f"secret://{clean_b}/{parsed.scope}/{parsed.key_name}")
    last_exc: Exception | None = None
    for candidate_ref in dict.fromkeys(refs_to_try):
        try:
            return secret_resolver.resolve(candidate_ref, environment=environment)
        except (KeyError, PermissionError, ValueError, RuntimeError, OSError) as exc:
            last_exc = exc
    assert last_exc is not None
    raise PermissionError(
        f"unable to resolve endpoint_secret_vars[{var_name!r}] ({parsed.raw_ref}): {last_exc}"
    ) from last_exc


def resolve_endpoint_url_template(
    endpoint_url: str,
    endpoint_secret_vars: Mapping[str, str] | None,
    *,
    secret_resolver: SecretResolver | None,
    environment: str = "local",
    candidate_backends: Sequence[str] = (),
) -> tuple[str, tuple[SecretValue, ...]]:
    """Interpolate ``{var}`` placeholders at the outbound edge and return resolved secrets."""
    placeholders = extract_endpoint_var_names(endpoint_url)
    if not placeholders:
        return endpoint_url, ()
    vars_map = normalize_endpoint_secret_vars(endpoint_secret_vars)
    if secret_resolver is None:
        raise PermissionError(
            "secret_resolver required to interpolate endpoint_secret_vars in endpoint_url"
        )
    expanded = endpoint_url
    resolved_secrets: list[SecretValue] = []
    for var_name in placeholders:
        raw_ref = vars_map.get(var_name)
        if not raw_ref:
            raise PermissionError(
                scrub_resolved_secrets(
                    f"endpoint_url placeholder {{{var_name}}} missing from endpoint_secret_vars",
                    resolved_secrets,
                )
            )
        try:
            secret_val = _resolve_one_endpoint_secret(
                var_name,
                raw_ref,
                secret_resolver=secret_resolver,
                environment=environment,
                candidate_backends=candidate_backends,
            )
        except (PermissionError, KeyError, ValueError, RuntimeError, OSError) as exc:
            raise PermissionError(scrub_resolved_secrets(str(exc), resolved_secrets)) from exc
        encoded_val = urllib_parse.quote(secret_val.reveal().strip(), safe="-._~")
        if not encoded_val:
            raise PermissionError(
                scrub_resolved_secrets(
                    f"resolved endpoint_secret_vars[{var_name!r}] value is empty",
                    resolved_secrets,
                )
            )
        expanded = expanded.replace(f"{{{var_name}}}", encoded_val)
        resolved_secrets.append(secret_val)
    return expanded, tuple(resolved_secrets)


def _extract_secret_tokens(secrets: Sequence[SecretValue | str]) -> list[str]:
    tokens: list[str] = []
    for item in secrets:
        raw = item.reveal() if isinstance(item, SecretValue) else str(item)
        cleaned = raw.strip()
        if not cleaned:
            continue
        tokens.append(cleaned)
        quoted = urllib_parse.quote(cleaned, safe="-._~")
        if quoted and quoted != cleaned:
            tokens.append(quoted)
    return sorted(dict.fromkeys(tokens), key=len, reverse=True)


def scrub_resolved_secrets(text: str, secrets: Sequence[SecretValue | str]) -> str:
    """Replace any resolved secret values in ``text`` with ``[REDACTED_SECRET]``."""
    if not text or not secrets:
        return text
    scrubbed = text
    for token in _extract_secret_tokens(secrets):
        scrubbed = scrubbed.replace(token, REDACTED_SECRET_PLACEHOLDER)
    return scrubbed


def _scrub_node(node: Any, tokens: Sequence[str]) -> Any:
    if isinstance(node, str):
        out = node
        for token in tokens:
            out = out.replace(token, REDACTED_SECRET_PLACEHOLDER)
        return out
    if isinstance(node, Mapping):
        return {k: _scrub_node(v, tokens) for k, v in node.items()}
    if isinstance(node, list):
        return [_scrub_node(v, tokens) for v in node]
    if isinstance(node, tuple):
        return tuple(_scrub_node(v, tokens) for v in node)
    return node


def scrub_resolved_secrets_in_payload(payload: Any, secrets: Sequence[SecretValue | str]) -> Any:
    """Recursively scrub resolved secret values across nested dicts, lists, and strings."""
    tokens = _extract_secret_tokens(secrets) if secrets else []
    return _scrub_node(payload, tokens) if tokens else payload


def probe_endpoint_secret_vars(
    endpoint_url: str,
    entry: Mapping[str, Any],
    probe_fn: Any,
    ctx: Mapping[str, Any],
) -> tuple[bool, str | None]:
    """Verify all ``endpoint_url`` placeholders and ``endpoint_secret_vars`` resolve cleanly."""
    placeholders = extract_endpoint_var_names(endpoint_url)
    vars_map = normalize_endpoint_secret_vars(entry.get("endpoint_secret_vars"))
    if any(name not in vars_map for name in placeholders):
        return False, None
    resolved_backend: str | None = None
    for var_ref in vars_map.values():
        ok, backend = probe_fn(var_ref, False, ctx)
        if not ok:
            return False, None
        resolved_backend = resolved_backend or backend
    return True, resolved_backend


__all__ = [
    "ENDPOINT_VAR_RE",
    "check_endpoint_secret_vars_readiness",
    "extract_endpoint_var_names",
    "normalize_endpoint_secret_vars",
    "probe_endpoint_secret_vars",
    "propagate_secret_ref_override_backend",
    "resolve_endpoint_url_template",
    "rewrite_endpoint_secret_vars_backend",
    "scrub_resolved_secrets",
    "scrub_resolved_secrets_in_payload",
]
