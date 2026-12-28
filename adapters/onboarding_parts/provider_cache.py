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
# safety-invariant: fail-closed partial provider listing cache retention guard
DEFAULT_PARTIAL_LISTING_MAX_DROP_RATIO = 0.5
_CLOCK_SKEW_TOLERANCE_SECONDS = 60


def norm_model_key(raw: str) -> str:
    """Normalize an upstream model id for catalog and retired-model diffing."""
    cleaned = raw.strip().lower()
    return cleaned[len("models/") :] if cleaned.startswith("models/") else cleaned


def provider_cache_key(provider: str, endpoint_url: str) -> str:
    """Build the composite ``(provider, endpoint_url)`` cache key."""
    return f"{provider.strip()}|{endpoint_url.strip().rstrip('/')}"


def lookup_cached_provider_entry(
    providers: Mapping[str, Any], provider: str, endpoint_url: str
) -> tuple[str | None, Mapping[str, Any] | None]:
    """Read cache entry by ``(provider, endpoint_url)`` with legacy single-key fallback."""
    clean_ep = endpoint_url.strip().rstrip("/")
    composite = provider_cache_key(provider, clean_ep)
    direct = providers.get(composite)
    if isinstance(direct, Mapping):
        return composite, direct
    legacy = providers.get(provider)
    if (
        isinstance(legacy, Mapping)
        and str(legacy.get("endpoint_url") or "").strip().rstrip("/") == clean_ep
    ):
        return provider, legacy
    return None, None


def is_partial_listing_drop(
    previous_entry: Any,
    fresh_entry: Mapping[str, Any],
    *,
    max_drop_ratio: float = DEFAULT_PARTIAL_LISTING_MAX_DROP_RATIO,
) -> bool:
    """Return True when a live ``/models`` listing drops >50% below a cached reachable listing."""
    if not isinstance(previous_entry, Mapping) or not previous_entry.get("reachable"):
        return False
    prev = previous_entry.get("discovered_models")
    if not isinstance(prev, list) or not prev:
        return False
    if not fresh_entry.get("reachable"):
        return True
    fresh = fresh_entry.get("discovered_models")
    fresh_n = len(fresh) if isinstance(fresh, list) else 0
    return ((len(prev) - fresh_n) / float(len(prev))) > max_drop_ratio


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


def read_retired_by_provider(retired_path: Path) -> dict[str, set[str]]:
    """Load normalized retired upstream model IDs grouped by provider."""
    if not retired_path.is_file():
        return {}
    try:
        raw = json.loads(retired_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    rows = raw.get("retired_models") if isinstance(raw, Mapping) else None
    out: dict[str, set[str]] = {}
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, Mapping):
            prov = str(row.get("provider") or "").strip()
            up = str(row.get("upstream_model") or "").strip()
            if prov and up:
                out.setdefault(prov, set()).add(norm_model_key(up))
    return out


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


def _format_provider_breakdown_row(row: Any) -> str | None:
    if not isinstance(row, Mapping):
        return None
    prov = str(row.get("provider") or "provider")
    disc = int(row.get("discovered_count") or 0)
    cat = int(row.get("cataloged_count") or 0)
    nc = int(row.get("deferred_non_chat_count") or 0)
    excl = int(row.get("watchlisted_or_excluded_count") or 0)
    ev = int(row.get("already_evaluated_count") or 0)
    untested = int(row.get("untested_chat_count", row.get("new_count") or 0))
    raw_sample = row.get("sample_untested_chat_models", row.get("sample_new_models"))
    sample = [str(s) for s in raw_sample[:3]] if isinstance(raw_sample, list) else []
    tail = f" [sample: {', '.join(sample)}]" if sample else ""
    excl_part = f", {excl} excluded" if excl > 0 else ""
    return (
        f"  - {prov}: {disc} discovered ({cat} cataloged, {nc} deferred non-chat"
        f"{excl_part}, {ev} evaluated, {untested} untested chat){tail}"
    )


def _format_reappeared_clause(rows: Sequence[Any], total_reappeared: int) -> str:
    if total_reappeared <= 0:
        return ""
    notes: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        reappeared = row.get("reappeared_retired")
        if isinstance(reappeared, list) and reappeared:
            prov = str(row.get("provider") or "provider")
            sample = ", ".join(str(m) for m in reappeared[:2])
            notes.append(f"{prov}: {sample}")
    detail = f" ({'; '.join(notes)})" if notes else ""
    return f"; reappeared retired: {total_reappeared}{detail}"


def _format_partial_guard_clause(discovery: Mapping[str, Any]) -> str:
    rejected = int(discovery.get("partial_listings_rejected") or 0)
    if rejected <= 0:
        return ""
    return f"; partial-listing guard retained cache for {rejected} provider(s)"


def _extract_provider_rows(discovery: Mapping[str, Any]) -> Sequence[Any]:
    raw_rows = discovery.get("providers")
    if isinstance(raw_rows, Sequence) and not isinstance(raw_rows, str | bytes):
        return raw_rows
    return ()


def _discovery_totals(discovery: Mapping[str, Any], rows: Sequence[Any]) -> tuple[int, ...]:
    total_disc = int(
        discovery.get("total_discovered_models")
        or sum(int(r.get("discovered_count") or 0) for r in rows if isinstance(r, Mapping))
    )
    return (
        total_disc,
        int(discovery.get("total_cataloged_models") or 0),
        int(discovery.get("total_deferred_non_chat_models") or 0),
        int(discovery.get("total_watchlisted_or_excluded_models") or 0),
        int(discovery.get("total_already_evaluated_models") or 0),
        int(
            discovery.get("total_untested_chat_candidates", discovery.get("total_new_models") or 0)
        ),
    )


def format_provider_discovery_line(
    discovery: Mapping[str, Any] | None, *, show_discovered: bool = False
) -> str | None:
    """Render compact one-line cloud discovery accounting or expanded per-provider breakdown."""
    if (
        not isinstance(discovery, Mapping)
        or (checked := int(discovery.get("providers_checked") or 0)) <= 0
    ):
        return None
    rows = _extract_provider_rows(discovery)
    total_disc, total_cat, total_nc, total_excl, total_eval, total_untested = _discovery_totals(
        discovery, rows
    )
    excl_bit = f", {total_excl} watchlisted/excluded" if total_excl > 0 else ""
    extra = _format_reappeared_clause(
        rows, int(discovery.get("total_reappeared_retired") or 0)
    ) + _format_partial_guard_clause(discovery)
    header = (
        f"Cloud discovery (24h cache): {total_disc} discovered ({total_cat} cataloged, "
        f"{total_nc} deferred non-chat{excl_bit}, {total_eval} evaluated, "
        f"{total_untested} untested chat) across {checked} provider(s){extra}"
    )
    if not show_discovered:
        return f"{header} — pass --show-discovered for breakdown"
    details = [line for row in rows if (line := _format_provider_breakdown_row(row))]
    return "\n".join([header, *details]) if details else header


def build_provider_summary(  # noqa: PLR0913
    provider: str,
    entry: Mapping[str, Any],
    *,
    source: str,
    accounted: set[str],
    retired: set[str],
    sample_limit: int,
    partial_rejected: bool = False,
    partial_note: str | None = None,
    cataloged: set[str] | None = None,
    watchlisted_or_excluded: set[tuple[str, str]] | None = None,
    evaluated: set[tuple[str, str]] | None = None,
    catalogs_dir: Path | None = None,
) -> dict[str, Any]:
    """Summarize one provider discovery row partitioned into mutually exclusive buckets."""
    from .provider_probe_helpers import partition_discovered_models  # noqa: PLC0415

    raw = entry.get("discovered_models")
    discovered = [str(m).strip() for m in raw if str(m).strip()] if isinstance(raw, list) else []
    cat_set = set(cataloged) if cataloged is not None else (set(accounted) - set(retired))
    raw_meta = entry.get("discovered_model_metadata")
    meta_map = raw_meta if isinstance(raw_meta, Mapping) else {}
    buckets = partition_discovered_models(
        provider,
        discovered,
        meta_map,
        cataloged=cat_set,
        retired=retired,
        watchlisted_or_excluded=watchlisted_or_excluded or set(),
        evaluated=evaluated or set(),
        catalogs_dir=catalogs_dir,
    )
    untested = buckets["untested_chat_candidates"]
    reappeared = [mid for mid in discovered if norm_model_key(mid) in retired]
    sample = untested[: max(1, int(sample_limit))]
    row: dict[str, Any] = {
        "provider": provider,
        "endpoint_url": entry.get("endpoint_url"),
        "source": source,
        "reachable": bool(entry.get("reachable")),
        "discovered_count": len(discovered),
        "cataloged_count": len(buckets["cataloged"]),
        "retired_count": len(buckets["retired"]),
        "deferred_non_chat_count": len(buckets["deferred_non_chat"]),
        "watchlisted_or_excluded_count": len(buckets["watchlisted_or_excluded"]),
        "already_evaluated_count": len(buckets["already_evaluated"]),
        "untested_chat_count": len(untested),
        "sample_untested_chat_models": sample,
        "new_count": len(untested),
        "sample_new_models": sample,
        "reappeared_retired": reappeared,
        "reappeared_retired_count": len(reappeared),
        "partial_listing_rejected": partial_rejected,
        "fetched_at_utc": entry.get("fetched_at_utc"),
    }
    if partial_note:
        row["partial_listing_note"] = partial_note
    return row


def provider_model_metadata_from_cache(
    cache_doc: Mapping[str, Any],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Extract cached per-model modality metadata grouped by provider and lowercase model ID."""
    providers = cache_doc.get("providers")
    if not isinstance(providers, Mapping):
        return {}
    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for raw_key, entry in sorted(providers.items()):
        if not isinstance(entry, Mapping) or not entry.get("reachable"):
            continue
        prov = str(entry.get("provider") or "").strip() or str(raw_key).split("|", 1)[0].strip()
        raw_meta = entry.get("discovered_model_metadata")
        if prov and isinstance(raw_meta, Mapping):
            bucket = grouped.setdefault(prov, {})
            for raw_id, meta in raw_meta.items():
                mid = str(raw_id).strip().lower()
                if mid and isinstance(meta, Mapping) and meta:
                    bucket[mid] = dict(meta)
    return grouped


__all__ = [
    "DEFAULT_PARTIAL_LISTING_MAX_DROP_RATIO",
    "DEFAULT_PROVIDER_CACHE_TTL_SECONDS",
    "DEFAULT_PROVIDER_MODELS_CACHE_PATH",
    "PROVIDER_MODELS_CACHE_ENV",
    "build_provider_summary",
    "format_provider_discovery_line",
    "is_cache_entry_fresh",
    "is_partial_listing_drop",
    "load_provider_models_cache",
    "lookup_cached_provider_entry",
    "norm_model_key",
    "provider_cache_key",
    "provider_model_metadata_from_cache",
    "read_retired_by_provider",
    "resolve_provider_cache_path",
    "save_provider_models_cache",
]
