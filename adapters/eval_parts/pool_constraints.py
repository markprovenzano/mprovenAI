"""Quota-constrained pool detection and discovery/variant concurrency capping."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.quota import shared_governor
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key, is_loopback_endpoint

from .infra_faults import find_catalog_slot_entry

CONSTRAINED_POOL_RPM_CEILING = 30
CONSTRAINED_DAILY_REQUEST_CEILING = 1000
CONSTRAINED_POOL_DISCOVERY_CONCURRENCY = 1


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def slot_pool_key(slot_entry: Mapping[str, Any]) -> str:
    """Derive the shared quota pool key for one catalog model slot."""
    return derive_pool_key(
        provider=str(slot_entry.get("provider") or "").strip(),
        endpoint_url=_opt_str(slot_entry.get("endpoint_url")),
        secret_ref=_opt_str(slot_entry.get("secret_ref")),
        quota_pool_key=_opt_str(slot_entry.get("quota_pool_key")),
    )


def _has_recorded_pressure(
    slot_entry: Mapping[str, Any], quota_state: Mapping[str, Any] | None
) -> bool:
    if not isinstance(quota_state, Mapping):
        return False
    bkey = derive_bucket_key(
        provider=str(slot_entry.get("provider") or "").strip(),
        endpoint_url=_opt_str(slot_entry.get("endpoint_url")),
        secret_ref=_opt_str(slot_entry.get("secret_ref")),
        quota_bucket_key=_opt_str(slot_entry.get("quota_bucket_key")),
    )
    pkey = slot_pool_key(slot_entry)
    for section, key in (("buckets", bkey), ("pools", pkey)):
        rows = quota_state.get(section)
        row = rows.get(key) if isinstance(rows, Mapping) else None
        if isinstance(row, Mapping) and (
            int(row.get("pressure_count") or 0) > 0 or int(row.get("consecutive_pressure") or 0) > 0
        ):
            return True
    return False


def _has_free_or_tight_quota_policy(slot_entry: Mapping[str, Any]) -> bool:
    qp = slot_entry.get("quota_policy")
    if not isinstance(qp, Mapping):
        return False
    budget = qp.get("monthly_budget_usd")
    daily = qp.get("daily_request_limit")
    if isinstance(budget, int | float) and not isinstance(budget, bool) and float(budget) <= 0:
        return True
    return (
        isinstance(daily, int)
        and not isinstance(daily, bool)
        and 0 < daily <= CONSTRAINED_DAILY_REQUEST_CEILING
    )


def is_quota_constrained_slot(
    slot_entry: Mapping[str, Any] | None, *, quota_state: Mapping[str, Any] | None = None
) -> bool:
    """Return True when a cloud slot runs on a shared, free-tier, or quota-constrained pool."""
    if not isinstance(slot_entry, Mapping):
        return False
    if str(slot_entry.get("privacy_tier") or "").strip() == "local_only":
        return False
    ep = _opt_str(slot_entry.get("endpoint_url"))
    if ep and is_loopback_endpoint(ep):
        return False
    if _opt_str(slot_entry.get("quota_pool_key")) or _has_recorded_pressure(
        slot_entry, quota_state
    ):
        return True
    rpm = slot_entry.get("rpm_limit")
    if (
        isinstance(rpm, int)
        and not isinstance(rpm, bool)
        and 0 < rpm <= CONSTRAINED_POOL_RPM_CEILING
    ):
        return True
    return _has_free_or_tight_quota_policy(slot_entry)


def _catalog_rows(models_catalog: Any) -> Sequence[Any]:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    return raw if isinstance(raw, Sequence) and not isinstance(raw, str | bytes) else ()


def constrained_pool_keys_from_catalog(
    models_catalog: Any, *, quota_state: Mapping[str, Any] | None = None
) -> set[str]:
    """Return shared pool keys for free or quota-constrained cloud slots in the catalog."""
    return {
        slot_pool_key(entry)
        for entry in _catalog_rows(models_catalog)
        if isinstance(entry, Mapping) and is_quota_constrained_slot(entry, quota_state=quota_state)
    }


def apply_constrained_discovery_pool_caps(
    jobs: Sequence[Mapping[str, Any]], ctx: Mapping[str, Any]
) -> set[str]:
    """Cap governor concurrency to 1 on constrained pools carrying discovery/variant jobs."""
    constrained = constrained_pool_keys_from_catalog(
        ctx.get("models_catalog"), quota_state=ctx.get("quota_state")
    )
    extra = ctx.get("constrained_pool_keys")
    if isinstance(extra, Sequence | set | frozenset) and not isinstance(extra, str | bytes):
        constrained.update(str(k).strip() for k in extra if str(k).strip())
    if not constrained:
        return constrained
    governor = ctx.get("quota_governor")
    active_gov = governor if governor is not None else shared_governor()
    if active_gov is None or active_gov.policy is None:
        return constrained
    models = ctx.get("models_catalog")
    for job in jobs:
        is_variant = bool(
            job.get("is_exploration_variant")
            or str(job.get("upstream_model_override") or "").strip()
        )
        if not is_variant:
            continue
        entry = find_catalog_slot_entry(models, str(job.get("slot_id") or "").strip())
        if isinstance(entry, Mapping) and (pkey := slot_pool_key(entry)) in constrained:
            active_gov.cap_pool_concurrency(pkey, CONSTRAINED_POOL_DISCOVERY_CONCURRENCY)
    return constrained


def constrained_exploration_targets(
    base_slot_by_prov: Mapping[str, str],
    by_id: Mapping[str, Mapping[str, Any]],
    quota_state: Mapping[str, Any] | None,
) -> tuple[list[str], list[str], dict[str, int]]:
    """Return constrained providers, their pool keys, and per-provider caps for exploration."""
    providers = sorted(
        prov
        for prov, sid in base_slot_by_prov.items()
        if is_quota_constrained_slot(by_id.get(sid), quota_state=quota_state)
    )
    pool_keys = sorted(
        {
            slot_pool_key(by_id[base_slot_by_prov[prov]])
            for prov in providers
            if base_slot_by_prov[prov] in by_id
        }
    )
    return providers, pool_keys, dict.fromkeys(providers, CONSTRAINED_POOL_DISCOVERY_CONCURRENCY)


__all__ = [
    "CONSTRAINED_DAILY_REQUEST_CEILING",
    "CONSTRAINED_POOL_DISCOVERY_CONCURRENCY",
    "CONSTRAINED_POOL_RPM_CEILING",
    "apply_constrained_discovery_pool_caps",
    "constrained_exploration_targets",
    "constrained_pool_keys_from_catalog",
    "is_quota_constrained_slot",
    "slot_pool_key",
]
