"""Endpoint validation, path joining, and reachability probe URL construction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .constants import ALLOWED_HTTP_SCHEMES, DEFAULT_HEALTH_PATH, DEFAULT_HEALTH_PATHS
from .namespace import live_transport


def is_valid_http_endpoint(url: Any) -> bool:
    """Return True when ``url`` is a well-formed ``http://`` or ``https://`` URL."""
    if not isinstance(url, str) or not url.strip():
        return False
    urllib_parse = live_transport("urllib_parse")
    parsed = urllib_parse.urlsplit(url.strip())
    return parsed.scheme.lower() in ALLOWED_HTTP_SCHEMES and bool(parsed.netloc)


def _path_segments(path: str) -> list[str]:
    """Split a URL path string into non-empty path segments."""
    return [seg for seg in path.split("/") if seg]


def _segment_overlap(base_segments: Sequence[str], path_segments: Sequence[str]) -> int:
    """Return the longest suffix/prefix segment overlap between base and relative path."""
    max_check = min(len(base_segments), len(path_segments))
    for size in range(max_check, 0, -1):
        if list(base_segments[-size:]) == list(path_segments[:size]):
            return size
    return 0


def _join_endpoint_path(endpoint_url: str, path: str) -> str:
    """Join ``endpoint_url`` with a relative ``path``, collapsing overlapping segments."""
    urllib_parse = live_transport("urllib_parse")
    base = endpoint_url.strip().rstrip("/")
    clean_path = path.strip()
    if not clean_path:
        return base
    parsed = urllib_parse.urlsplit(base)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if clean_path == "/":
        return f"{origin}/"
    normalized = clean_path if clean_path.startswith("/") else f"/{clean_path}"
    if parsed.path.rstrip("/").endswith(normalized):
        return base
    base_segs = _path_segments(parsed.path)
    path_segs = _path_segments(normalized)
    overlap = _segment_overlap(base_segs, path_segs)
    merged = f"{origin}/{'/'.join(base_segs + path_segs[overlap:])}"
    return f"{merged}?{parsed.query}" if parsed.query else merged


def _append_unique(items: list[str], candidate: str) -> None:
    """Append ``candidate`` to ``items`` while preserving order and uniqueness."""
    if candidate not in items:
        items.append(candidate)


def _normalize_health_paths(raw_paths: Any) -> tuple[str, ...]:
    """Normalize a sequence of non-blank probe paths while preserving order and uniqueness."""
    if not isinstance(raw_paths, Sequence) or isinstance(raw_paths, str | bytes):
        return ()
    cleaned: list[str] = []
    for item in raw_paths:
        if isinstance(item, str) and item.strip():
            _append_unique(cleaned, item.strip())
    return tuple(cleaned)


def resolve_probe_paths(
    model_entry: Mapping[str, Any],
    *,
    health_path: str | None = None,
    health_paths: Sequence[str] | None = None,
    default_health_paths: Sequence[str] = DEFAULT_HEALTH_PATHS,
) -> tuple[str, ...]:
    """Resolve ordered HTTP GET probe paths from caller overrides, catalog metadata, or defaults."""
    explicit_many = _normalize_health_paths(health_paths)
    if explicit_many:
        return explicit_many
    if isinstance(health_path, str) and health_path.strip():
        return (health_path.strip(),)
    catalog_paths = _normalize_health_paths(model_entry.get("health_paths"))
    if catalog_paths:
        return catalog_paths
    fallback = _normalize_health_paths(default_health_paths)
    return fallback or (DEFAULT_HEALTH_PATH,)


def _build_candidate_probe_urls(endpoint_url: str, candidate_paths: Sequence[str]) -> list[str]:
    """Build ordered, deduplicated reachability probe URLs for an endpoint and path list."""
    urllib_parse = live_transport("urllib_parse")
    base = endpoint_url.strip().rstrip("/")
    parsed = urllib_parse.urlsplit(base)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    has_base_path = bool(parsed.path.strip("/"))
    urls: list[str] = []
    for raw_path in candidate_paths:
        clean = raw_path.strip()
        if not clean:
            continue
        _append_unique(urls, _join_endpoint_path(base, clean))
        if has_base_path and clean != "/":
            normalized = clean if clean.startswith("/") else f"/{clean}"
            _append_unique(urls, f"{origin}{normalized}")
    return urls or [base]
