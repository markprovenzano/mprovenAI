"""Redacted 24-hour TTL cache I/O and summary formatting for cloud ``/models`` discovery."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_PROVIDER_MODELS_CACHE_PATH = Path("ledger/provider_models_cache.json")
PROVIDER_MODELS_CACHE_ENV = "MPROVEN_PROVIDER_MODELS_CACHE_PATH"
DEFAULT_PROVIDER_CACHE_TTL_SECONDS = 86_400
_CLOCK_SKEW_TOLERANCE_SECONDS = 60


def norm_model_key(raw: str) -> str:
    """Normalize an upstream model id for catalog and retired-model diffing."""
    cleaned = raw.strip().lower()
    return cleaned[len("models/") :] if cleaned.startswith("models/") else cleaned


def resolve_provider_cache_path(
    cache_path: Path | str | None = None, *, workspace_root: Path | None = None
) -> Path | None:
    """Resolve the redacted provider discovery cache path strictly outside ``catalogs/``."""
    if cache_path is not None:
        return Path(cache_path)
    if override := os.environ.get(PROVIDER_MODELS_CACHE_ENV, "").strip():
        return Path(override)
    if "unittest" in sys.modules:
        return None
    return (workspace_root or Path(".")) / DEFAULT_PROVIDER_MODELS_CACHE_PATH


def _guard_outside_catalogs(path: Path) -> None:
    if "catalogs" in [part.lower() for part in path.resolve().parts]:
        raise ValueError(f"provider discovery cache path must stay outside catalogs/: {path}")


def load_provider_models_cache(path: Path | None) -> dict[str, Any]:
    """Read an existing redacted provider discovery cache, returning a clean empty envelope."""
    empty: dict[str, Any] = {
        "version": 1,
        "ttl_seconds": DEFAULT_PROVIDER_CACHE_TTL_SECONDS,
        "providers": {},
    }
    if path is None or not path.is_file():
        return empty
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(parsed, Mapping):
        return empty
    providers = parsed.get("providers")
    return {
        "version": 1,
        "ttl_seconds": int(parsed.get("ttl_seconds") or DEFAULT_PROVIDER_CACHE_TTL_SECONDS),
        "providers": dict(providers) if isinstance(providers, Mapping) else {},
    }


def save_provider_models_cache(path: Path | None, payload: Mapping[str, Any]) -> None:
    """Atomically write a secret/PII-redacted discovery cache outside ``catalogs/``."""
    if path is None:
        return
    _guard_outside_catalogs(path)
    redacted = dict(redact_payload_values(dict(payload), redact_pii=True))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(redacted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def is_cache_entry_fresh(cached: Any, *, endpoint: str, now_epoch: float, ttl_seconds: int) -> bool:
    """Return True when ``cached`` matches ``endpoint``, succeeded, and is inside TTL."""
    if not isinstance(cached, Mapping) or not cached.get("reachable"):
        return False
    if str(cached.get("endpoint_url") or "").strip().rstrip("/") != endpoint:
        return False
    raw_epoch = cached.get("fetched_epoch")
    if not isinstance(raw_epoch, int | float) or isinstance(raw_epoch, bool):
        return False
    age = now_epoch - float(raw_epoch)
    return -_CLOCK_SKEW_TOLERANCE_SECONDS <= age < max(1, int(ttl_seconds))


def _format_provider_highlight(row: Any) -> str | None:
    if not isinstance(row, Mapping) or int(row.get("new_count") or 0) <= 0:
        return None
    prov = str(row.get("provider") or "provider")
    raw_sample = row.get("sample_new_models")
    sample = [str(s) for s in raw_sample[:3]] if isinstance(raw_sample, list) else []
    suffix = f" ({', '.join(sample)})" if sample else ""
    return f"{prov}: {int(row['new_count'])}{suffix}"


def format_provider_discovery_line(discovery: Mapping[str, Any] | None) -> str | None:
    """Render one compact affirmative summary line for cloud ``/models`` discovery diffs."""
    if not isinstance(discovery, Mapping):
        return None
    checked = int(discovery.get("providers_checked") or 0)
    if checked <= 0:
        return None
    total_new = int(discovery.get("total_new_models") or 0)
    if total_new <= 0:
        return (
            f"Cloud /models discovery (24h cache): 0 new unaccounted models "
            f"across {checked} provider(s)"
        )
    raw_rows = discovery.get("providers")
    rows = (
        raw_rows if isinstance(raw_rows, Sequence) and not isinstance(raw_rows, str | bytes) else ()
    )
    highlights = [h for row in rows if (h := _format_provider_highlight(row))]
    detail = f" -- {'; '.join(highlights)}" if highlights else ""
    return (
        f"Cloud /models discovery (24h cache): {total_new} new unaccounted model(s) "
        f"across {checked} provider(s){detail}"
    )


__all__ = [
    "DEFAULT_PROVIDER_CACHE_TTL_SECONDS",
    "DEFAULT_PROVIDER_MODELS_CACHE_PATH",
    "PROVIDER_MODELS_CACHE_ENV",
    "format_provider_discovery_line",
    "is_cache_entry_fresh",
    "load_provider_models_cache",
    "norm_model_key",
    "resolve_provider_cache_path",
    "save_provider_models_cache",
]
