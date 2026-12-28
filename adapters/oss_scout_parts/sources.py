"""Offline manifest loader and read-only GitHub public metadata fetcher for OSS scouting."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver, SecretValue, parse_secret_ref
from adapters.onboarding_parts.trending_http import (
    DEFAULT_TRENDING_TIMEOUT_SECONDS,
    as_map,
    clean_tags,
    fetch_json_endpoint,
    redact_url,
    safe_int,
    source_status,
)
from adapters.secrets import build_default_secret_resolver_registry
from adapters.transport import HttpProbeCallable

DEFAULT_GITHUB_SECRET_REF = "secret://bitwarden/workspace/github_api_token"
GITHUB_API_BASE = "https://api.github.com/repos"
# safety-invariant: bounded HTTP timeout for public OSS repository metadata fetches
DEFAULT_OSS_SCOUT_TIMEOUT_SECONDS = DEFAULT_TRENDING_TIMEOUT_SECONDS
# safety-invariant: bounded README excerpt length kept inside untrusted-output scanning limits
MAX_README_EXCERPT_CHARS = 4000
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HTTP_AUTH_CODES = frozenset({401, 403})
_MIN_SLUG_PARTS = 2


def normalize_repo_slug(raw: str) -> str | None:
    """Extract a clean ``owner/repo`` slug from a GitHub URL or slug string."""
    text = str(raw or "").strip().rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if text.lower().startswith(prefix):
            text = text[len(prefix) :]
            break
    parts = [p for p in text.split("/") if p]
    if len(parts) < _MIN_SLUG_PARTS:
        return None
    slug = f"{parts[0]}/{parts[1]}"
    return slug if _REPO_SLUG_RE.fullmatch(slug) else None


def resolve_optional_github_token(
    *,
    secret_resolver: SecretResolver | None = None,
    preferred_secret_backend: str | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    environment: str = "local",
) -> tuple[SecretValue | None, str, str | None]:
    """Resolve optional read-only GitHub Bearer token with clean anonymous fallback."""
    parsed = parse_secret_ref(DEFAULT_GITHUB_SECRET_REF)
    backend = (preferred_secret_backend or "").strip() or parsed.adapter_id
    target_ref = f"secret://{backend}/{parsed.scope}/{parsed.key_name}"
    resolver = secret_resolver or build_default_secret_resolver_registry(
        secrets_catalog=secrets_catalog
    )
    try:
        resolved = resolver.resolve(target_ref, environment=environment)
    except (KeyError, PermissionError, ValueError, RuntimeError, OSError):
        return None, "anonymous", None
    if not isinstance(resolved, SecretValue) or not resolved.reveal().strip():
        return None, "anonymous", None
    return resolved, "authenticated", backend


def _decode_github_readme(payload: Any) -> str:
    if not isinstance(payload, Mapping):
        return ""
    raw_content = str(payload.get("content") or "").strip()
    if not raw_content:
        return ""
    encoding = str(payload.get("encoding") or "base64").strip().lower()
    if encoding == "base64":
        try:
            decoded = base64.b64decode(raw_content, validate=False).decode(
                "utf-8", errors="replace"
            )
        except (ValueError, OSError):
            return ""
        return decoded[:MAX_README_EXCERPT_CHARS]
    return raw_content[:MAX_README_EXCERPT_CHARS]


def _fetch_with_optional_auth(  # noqa: PLR0913
    url: str,
    *,
    http_transport: HttpProbeCallable | None,
    token: SecretValue | None,
    timeout_seconds: int,
    auth_mode: str,
) -> tuple[Any | None, int | None, str | None, str]:
    secrets = (token,) if token is not None else ()
    hdrs = (
        {
            "Authorization": f"Bearer {token.reveal().strip()}",
            "Accept": "application/vnd.github+json",
        }
        if token is not None
        else {"Accept": "application/vnd.github+json"}
    )
    payload, code, error = fetch_json_endpoint(
        url,
        http_transport=http_transport,
        extra_headers=hdrs,
        timeout_seconds=timeout_seconds,
        resolved_secrets=secrets,
    )
    if payload is None and token is not None and code in _HTTP_AUTH_CODES:
        auth_mode = "anonymous_fallback"
        payload, code, error = fetch_json_endpoint(
            url,
            http_transport=http_transport,
            extra_headers={"Accept": "application/vnd.github+json"},
            timeout_seconds=timeout_seconds,
            resolved_secrets=secrets,
        )
    return payload, code, error, auth_mode


def fetch_github_repo_candidate(  # noqa: PLR0913
    repo_spec: str,
    *,
    http_transport: HttpProbeCallable | None = None,
    secret_resolver: SecretResolver | None = None,
    preferred_secret_backend: str | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    timeout_seconds: int = DEFAULT_OSS_SCOUT_TIMEOUT_SECONDS,
    fetch_readme: bool = True,
    environment: str = "local",
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Fetch public GitHub repo + optional README metadata strictly read-only."""
    slug = normalize_repo_slug(repo_spec)
    if slug is None:
        return None, source_status("github", "invalid_repo", None, 0, f"invalid repo: {repo_spec}")
    token, auth_mode, backend = resolve_optional_github_token(
        secret_resolver=secret_resolver,
        preferred_secret_backend=preferred_secret_backend,
        secrets_catalog=secrets_catalog,
        environment=environment,
    )
    repo_url = f"{GITHUB_API_BASE}/{slug}"
    payload, code, error, auth_mode = _fetch_with_optional_auth(
        repo_url,
        http_transport=http_transport,
        token=token,
        timeout_seconds=timeout_seconds,
        auth_mode=auth_mode,
    )
    if not isinstance(payload, Mapping):
        return None, source_status(
            f"github:{slug}",
            "unavailable",
            code,
            0,
            error or "GitHub repository metadata unavailable",
            auth_mode=auth_mode,
            secret_backend=backend,
        )
    readme_excerpt = ""
    if fetch_readme:
        readme_payload, _rc, _re, auth_mode = _fetch_with_optional_auth(
            f"{repo_url}/readme",
            http_transport=http_transport,
            token=token if auth_mode == "authenticated" else None,
            timeout_seconds=timeout_seconds,
            auth_mode=auth_mode,
        )
        readme_excerpt = _decode_github_readme(readme_payload)
    lic_map = as_map(payload.get("license"))
    spdx = str(lic_map.get("spdx_id") or lic_map.get("key") or "").strip()
    html_url = redact_url(str(payload.get("html_url") or f"https://github.com/{slug}"))
    candidate: dict[str, Any] = {
        "source_kind": "github_repo",
        "repo": slug,
        "title": str(payload.get("full_name") or slug).strip(),
        "source_ref": html_url,
        "repo_url": html_url,
        "license": spdx,
        "description": str(payload.get("description") or "").strip(),
        "readme_excerpt": readme_excerpt,
        "archived": bool(payload.get("archived", False)),
        "disabled": bool(payload.get("disabled", False)),
        "stars": safe_int(payload.get("stargazers_count")),
        "capability_tags": clean_tags(payload.get("topics")),
        "supports_offline": True,
    }
    return candidate, source_status(
        f"github:{slug}", "ok", code, 1, auth_mode=auth_mode, secret_backend=backend
    )


def load_oss_candidates_input(
    source_input: Path | str | Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], str | None]:
    """Load OSS, Google research notebook, or legacy pattern candidates from JSON or objects."""
    if isinstance(source_input, Path | str):
        path = Path(source_input)
        if not path.is_file():
            return [], f"OSS scout manifest file is absent: {path}"
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return [], f"Unable to parse OSS scout manifest JSON: {exc}"
    else:
        parsed = source_input
    raw_list: Any = parsed.get("candidates") if isinstance(parsed, Mapping) else parsed
    if not isinstance(raw_list, Sequence) or isinstance(raw_list, str | bytes):
        return [], "OSS scout input requires a list of candidate objects or a 'candidates' array."
    items = [dict(item) for item in raw_list if isinstance(item, Mapping)]
    return items, None


__all__ = [
    "DEFAULT_GITHUB_SECRET_REF",
    "DEFAULT_OSS_SCOUT_TIMEOUT_SECONDS",
    "GITHUB_API_BASE",
    "MAX_README_EXCERPT_CHARS",
    "fetch_github_repo_candidate",
    "load_oss_candidates_input",
    "normalize_repo_slug",
    "resolve_optional_github_token",
]
