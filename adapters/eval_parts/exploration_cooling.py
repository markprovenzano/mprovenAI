"""Long-cooling bucket and shared provider pool filtering ahead of exploration selection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import parse_secret_ref
from adapters.quota import peek_slot_cooldown_detail
from adapters.quota_engine.compat_bridge import (
    engine_slot_cooldown_detail,
    provider_has_account_wide_windows,
    shared_quota_engine,
)
from adapters.quota_parts.buckets import (
    derive_bucket_key,
    derive_pool_key,
    endpoint_host,
    safe_bucket_token,
)
from adapters.quota_parts.slot_faults import slot_fault_key
from adapters.quota_parts.trickle import resolve_sweep_cooldown_skip_seconds


def _row_cooldown_remaining(row: Any, now: float) -> float:
    if not isinstance(row, Mapping):
        return 0.0
    cool = row.get("cooldown_until", 0)
    reset = row.get("header_reset_until", 0)
    cool_f = float(cool) if isinstance(cool, int | float) and not isinstance(cool, bool) else 0.0
    reset_f = (
        float(reset) if isinstance(reset, int | float) and not isinstance(reset, bool) else 0.0
    )
    return max(0.0, max(cool_f, reset_f) - now)


def _rewrite_secret(secret_ref: str | None, backend: str | None) -> str | None:
    if not secret_ref or not backend:
        return secret_ref
    try:
        parsed = parse_secret_ref(secret_ref)
    except ValueError:
        return secret_ref
    return f"secret://{backend}/{parsed.scope}/{parsed.key_name}"


def _prefix_max_cooldown(rows: Mapping[str, Any], prefix: str, now: float) -> float:
    best = 0.0
    for key, row in rows.items():
        if str(key).startswith(prefix):
            best = max(best, _row_cooldown_remaining(row, now))
    return best


def _slot_max_cooldown_seconds(  # noqa: PLR0913
    model: Mapping[str, Any],
    *,
    buckets: Mapping[str, Any],
    pools: Mapping[str, Any],
    faults: Mapping[str, Any],
    now: float,
    resolved_backend: str | None,
    governor: Any,
    quota_engine: Any = None,
) -> float:
    slot_id = str(model.get("model_id") or "").strip()
    prov = str(model.get("provider") or "").strip()
    ep = str(model.get("endpoint_url") or "").strip() or None
    raw_sec = str(model.get("secret_ref") or "").strip() or None
    alt_sec = _rewrite_secret(raw_sec, resolved_backend)
    bk_explicit = str(model.get("quota_bucket_key") or "").strip() or None
    pk_explicit = str(model.get("quota_pool_key") or "").strip() or None
    use_shared_pool = bool(pk_explicit) or provider_has_account_wide_windows(prov)
    best = 0.0
    for sec in dict.fromkeys((raw_sec, alt_sec)):
        bkey = derive_bucket_key(
            provider=prov, endpoint_url=ep, secret_ref=sec, quota_bucket_key=bk_explicit
        )
        best = max(
            best,
            _row_cooldown_remaining(buckets.get(bkey), now),
            _row_cooldown_remaining(faults.get(slot_fault_key(bkey, slot_id)), now),
        )
        if use_shared_pool:
            pkey = derive_pool_key(
                provider=prov, endpoint_url=ep, secret_ref=sec, quota_pool_key=pk_explicit
            )
            best = max(best, _row_cooldown_remaining(pools.get(pkey), now))
    host = endpoint_host(ep)
    prov_tok = safe_bucket_token(prov or "unspecified")
    if use_shared_pool:
        best = max(best, _prefix_max_cooldown(pools, f"pool|{prov_tok}|{host}|", now))
    if not bk_explicit and use_shared_pool:
        best = max(best, _prefix_max_cooldown(buckets, f"{prov_tok}|{host}|", now))
    if governor is not None:
        rem, _k, _sc = peek_slot_cooldown_detail(
            model, governor=governor, secret_ref_override=alt_sec
        )
        best = max(best, float(rem))
    active_engine = quota_engine if quota_engine is not None else shared_quota_engine()
    e_rem, _ek, _esc = engine_slot_cooldown_detail(model, engine=active_engine, now=now)
    best = max(best, float(e_rem))
    return best


def _mapping_section(state: Mapping[str, Any] | None, key: str) -> Mapping[str, Any]:
    raw = state.get(key) if isinstance(state, Mapping) else None
    return raw if isinstance(raw, Mapping) else {}


def _model_rows(models: Sequence[Mapping[str, Any]] | None) -> list[tuple[str, Mapping[str, Any]]]:
    if not isinstance(models, Sequence) or isinstance(models, str | bytes):
        return []
    return [
        (slot_id, model)
        for model in models
        if isinstance(model, Mapping) and (slot_id := str(model.get("model_id") or "").strip())
    ]


def long_cooling_slot_ids(  # noqa: PLR0913
    state: Mapping[str, Any] | None,
    models: Sequence[Mapping[str, Any]] | None,
    now: float,
    *,
    skip_threshold_seconds: float | None = None,
    resolved_backends: Mapping[str, str] | None = None,
    governor: Any = None,
    quota_engine: Any = None,
) -> set[str]:
    """Return slots whose bucket, pool, or slot cooldown exceeds ``sweep_cooldown_skip_seconds``."""
    threshold = (
        resolve_sweep_cooldown_skip_seconds()
        if skip_threshold_seconds is None
        else max(0.0, float(skip_threshold_seconds))
    )
    b_map = _mapping_section(state, "buckets")
    p_map = _mapping_section(state, "pools")
    f_map = _mapping_section(state, "slot_cooldowns")
    backends = resolved_backends or {}
    return {
        slot_id
        for slot_id, model in _model_rows(models)
        if _slot_max_cooldown_seconds(
            model,
            buckets=b_map,
            pools=p_map,
            faults=f_map,
            now=now,
            resolved_backend=backends.get(slot_id),
            governor=governor,
            quota_engine=quota_engine,
        )
        > threshold
    }


def provider_models_from_cache(cache_doc: Mapping[str, Any]) -> dict[str, list[str]]:
    """Extract deduplicated reachable upstream model lists grouped by provider."""
    providers = cache_doc.get("providers")
    if not isinstance(providers, Mapping):
        return {}
    grouped: dict[str, list[str]] = {}
    for raw_key, entry in sorted(providers.items()):
        if not isinstance(entry, Mapping) or not entry.get("reachable"):
            continue
        prov = str(entry.get("provider") or "").strip() or str(raw_key).split("|", 1)[0].strip()
        models = entry.get("discovered_models")
        if prov and isinstance(models, list):
            bucket = grouped.setdefault(prov, [])
            for item in models:
                mid = str(item).strip()
                if mid and mid not in bucket:
                    bucket.append(mid)
    return grouped


__all__ = [
    "long_cooling_slot_ids",
    "provider_models_from_cache",
]
