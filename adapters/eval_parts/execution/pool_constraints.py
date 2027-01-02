"""Dynamic quota-constrained pool detection and API-limit concurrency pacing."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.faults.infra_faults import find_catalog_slot_entry
from adapters.quota import shared_governor
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key, is_loopback_endpoint
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.trickle import (
    active_aimd_policy_or_default,
    dynamic_pool_concurrency_ceiling,
)
from adapters.quota_parts.windows import is_persisted_headroom_fresh


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def slot_pool_key(slot_entry: Mapping[str, Any]) -> str:
    """Derive the shared quota pool key for one catalog model slot."""
    return derive_pool_key(
        provider=str(slot_entry.get("provider") or "").strip(),
        endpoint_url=_opt_str(slot_entry.get("endpoint_url")),
        secret_ref=_opt_str(slot_entry.get("secret_ref")),
        quota_pool_key=_opt_str(slot_entry.get("quota_pool_key")),
    )


def _row_headroom(row: Mapping[str, Any], moment: float) -> tuple[int | None, int | None, bool]:
    rem = (
        _opt_int(row.get("remaining_requests"))
        if is_persisted_headroom_fresh(row, moment)
        else None
    )
    lim = _opt_int(row.get("limit_requests") or row.get("effective_rpm_limit"))
    pressured = (
        int(row.get("consecutive_pressure") or 0) > 0
        or float(row.get("cooldown_until") or 0.0) > moment
    )
    return rem, lim, pressured


def _live_headroom(
    slot_entry: Mapping[str, Any],
    quota_state: Mapping[str, Any] | None,
    *,
    now: float | None = None,
) -> tuple[int | None, int | None, bool]:
    """Return ``(remaining_requests, limit_requests, has_pressure)`` ignoring expired headroom."""
    if not isinstance(quota_state, Mapping):
        return None, None, False
    moment = time.time() if now is None else float(now)
    bkey = derive_bucket_key(
        provider=str(slot_entry.get("provider") or "").strip(),
        endpoint_url=_opt_str(slot_entry.get("endpoint_url")),
        secret_ref=_opt_str(slot_entry.get("secret_ref")),
        quota_bucket_key=_opt_str(slot_entry.get("quota_bucket_key")),
    )
    pkey = slot_pool_key(slot_entry)
    rem: int | None = None
    lim: int | None = None
    pressured = False
    for section, key in (("buckets", bkey), ("pools", pkey)):
        rows = quota_state.get(section)
        row = rows.get(key) if isinstance(rows, Mapping) else None
        if not isinstance(row, Mapping):
            continue
        r_val, l_val, p_flag = _row_headroom(row, moment)
        if r_val is not None:
            rem = r_val if rem is None else min(rem, r_val)
        if l_val is not None:
            lim = l_val if lim is None else min(lim, l_val)
        pressured = pressured or p_flag
    return rem, lim, pressured


def is_quota_constrained_slot(
    slot_entry: Mapping[str, Any] | None,
    *,
    quota_state: Mapping[str, Any] | None = None,
    policy: AimdPolicy | None = None,
    now: float | None = None,
) -> bool:
    """Return True when live pressure, low headroom, or tight RPM constrains a cloud slot."""
    if not isinstance(slot_entry, Mapping):
        return False
    ep = _opt_str(slot_entry.get("endpoint_url"))
    if str(slot_entry.get("privacy_tier") or "").strip() == "local_only" or (
        ep and is_loopback_endpoint(ep)
    ):
        return False
    pol = active_aimd_policy_or_default(policy)
    rem, lim, has_pressure = _live_headroom(slot_entry, quota_state, now=now)
    low_headroom = (
        rem is not None and lim is not None and lim > 0 and (rem / lim) <= pol.low_headroom_ratio
    )
    rpm = _opt_int(slot_entry.get("rpm_limit"))
    tight_rpm = rpm is not None and 0 < rpm <= pol.tight_rpm_threshold
    shared_tight = bool(
        _opt_str(slot_entry.get("quota_pool_key"))
        and rpm is not None
        and 0 < rpm <= pol.rpm_per_concurrency_unit
    )
    return bool(has_pressure or low_headroom or tight_rpm or shared_tight)


def dynamic_slot_pool_concurrency(
    slot_entry: Mapping[str, Any] | None,
    *,
    quota_state: Mapping[str, Any] | None = None,
    policy: AimdPolicy | None = None,
    now: float | None = None,
) -> int:
    """Compute dynamic concurrency ceiling from live headroom and explicit rate capacity."""
    rem, lim, has_pressure = (
        _live_headroom(slot_entry, quota_state, now=now)
        if isinstance(slot_entry, Mapping)
        else (None, None, False)
    )
    return dynamic_pool_concurrency_ceiling(
        slot_entry,
        policy=policy,
        remaining_requests=rem,
        limit_requests=lim,
        has_pressure=has_pressure,
    )


def _catalog_rows(models_catalog: Any) -> Sequence[Any]:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    return raw if isinstance(raw, Sequence) and not isinstance(raw, str | bytes) else ()


def constrained_pool_keys_from_catalog(
    models_catalog: Any,
    *,
    quota_state: Mapping[str, Any] | None = None,
    policy: AimdPolicy | None = None,
) -> set[str]:
    """Return shared pool keys for free or tight-ceiling cloud slots in the catalog."""
    return {
        slot_pool_key(entry)
        for entry in _catalog_rows(models_catalog)
        if isinstance(entry, Mapping)
        and is_quota_constrained_slot(entry, quota_state=quota_state, policy=policy)
    }


def apply_constrained_discovery_pool_caps(
    jobs: Sequence[Mapping[str, Any]], ctx: Mapping[str, Any]
) -> set[str]:
    """Apply dynamic header/catalog concurrency ceilings on constrained variant pools."""
    quota_state = ctx.get("quota_state")
    governor = ctx.get("quota_governor")
    active_gov = governor if governor is not None else shared_governor()
    pol = active_gov.policy if active_gov is not None else None
    constrained = constrained_pool_keys_from_catalog(
        ctx.get("models_catalog"), quota_state=quota_state, policy=pol
    )
    extra = ctx.get("constrained_pool_keys")
    if isinstance(extra, Sequence | set | frozenset) and not isinstance(extra, str | bytes):
        constrained.update(str(k).strip() for k in extra if str(k).strip())
    if not constrained or active_gov is None or active_gov.policy is None:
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
            cap = dynamic_slot_pool_concurrency(entry, quota_state=quota_state, policy=pol)
            active_gov.cap_pool_concurrency(pkey, cap)
    return constrained


def constrained_exploration_targets(
    base_slot_by_prov: Mapping[str, str],
    by_id: Mapping[str, Mapping[str, Any]],
    quota_state: Mapping[str, Any] | None,
    *,
    policy: AimdPolicy | None = None,
) -> tuple[list[str], list[str], dict[str, int]]:
    """Return constrained providers, pool keys, and dynamic per-provider caps."""
    providers = sorted(
        prov
        for prov, sid in base_slot_by_prov.items()
        if is_quota_constrained_slot(by_id.get(sid), quota_state=quota_state, policy=policy)
    )
    pool_keys = sorted(
        {
            slot_pool_key(by_id[base_slot_by_prov[prov]])
            for prov in providers
            if base_slot_by_prov[prov] in by_id
        }
    )
    caps = {
        prov: dynamic_slot_pool_concurrency(
            by_id.get(base_slot_by_prov[prov]), quota_state=quota_state, policy=policy
        )
        for prov in providers
    }
    return providers, pool_keys, caps


__all__ = [
    "apply_constrained_discovery_pool_caps",
    "constrained_exploration_targets",
    "constrained_pool_keys_from_catalog",
    "dynamic_slot_pool_concurrency",
    "is_quota_constrained_slot",
    "slot_pool_key",
]
