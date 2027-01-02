"""Long-cooling bucket and shared provider pool filtering ahead of exploration selection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import parse_secret_ref
from adapters.quota import DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS, peek_slot_cooldown_detail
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


def find_catalog_slot_entry(models_catalog: Any, slot_id: str) -> Mapping[str, Any] | None:
    """Locate one model catalog dictionary matching ``slot_id``."""
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (models_catalog if isinstance(models_catalog, Sequence) else ())
    )
    if isinstance(raw, str | bytes):
        return None
    for entry in raw:
        if isinstance(entry, Mapping) and str(entry.get("model_id") or "").strip() == slot_id:
            return entry
    return None


def _base_infra_metric(job: Mapping[str, Any]) -> dict[str, Any]:
    raw_case = job.get("case")
    case: Mapping[str, Any] = raw_case if isinstance(raw_case, Mapping) else {}
    return {
        "pass_index": int(job.get("pass_index") or 1),
        "tested_role": str(job.get("tested_role") or "drafter"),
        "slot_id": str(job.get("display_slot_id") or job.get("slot_id") or ""),
        "base_slot_id": str(job.get("slot_id") or ""),
        "upstream_model": job.get("upstream_model_override"),
        "upstream_model_override": job.get("upstream_model_override"),
        "checker_slot_id": str(job.get("checker_slot_id") or ""),
        "case_id": str(case.get("case_id") or ""),
        "role_id": case.get("role_id"),
        "skill_id": case.get("skill_id"),
        "status": "blocked",
        "agreement_status": "blocked",
        "verdict_valid": False,
        "fault_owner": "drafter",
        "latency_ms": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "rate_limited": False,
        "billing_required": False,
        "dead_model": False,
        "transient_error": True,
        "checker_infra": False,
        "infra_fault": True,
        "fault_class": None,
        "fault_attribution": None,
        "last_http_status": None,
        "estimated_cost_usd": 0.0,
        "is_exploration_variant": bool(job.get("is_exploration_variant", False)),
    }


def build_checker_unavailable_metric(job: Mapping[str, Any]) -> dict[str, Any]:
    """Build a neutral checker-pairing skip metric without penalizing drafter health."""
    return {
        **_base_infra_metric(job),
        "fault_owner": "checker",
        "fault_role": "checker",
        "checker_infra": True,
        "infra_fault": False,
        "transient_error": False,
        "checker_failure_ids": ["checker_unavailable"],
        "failure_reason": "checker_unavailable",
        "last_error_reason": "No distinct-lineage ready checker slot available.",
        "reward_signal": None,
    }


def build_timeout_metric(job: Mapping[str, Any], elapsed_ms: int) -> dict[str, Any]:
    """Build a structured single-job timeout metric isolating the slow call from sibling slots."""
    return {
        **_base_infra_metric(job),
        "latency_ms": max(1, int(elapsed_ms)),
        "job_timed_out": True,
        "failure_reason": "request_timeout",
        "last_error_reason": f"Per-job latency timeout exceeded ({elapsed_ms}ms).",
        "reward_signal": None,
    }


def build_skipped_cooling_metric(
    job: Mapping[str, Any],
    remaining_seconds: float,
    cooling_key: str,
    *,
    cooldown_scope: str = "pool",
) -> dict[str, Any]:
    """Build a pool or slot-timeout cooldown skip metric without issuing an HTTP call."""
    rounded, is_slot = (
        round(max(0.0, float(remaining_seconds)), 3),
        cooldown_scope == "slot_timeout",
    )
    msg = (
        f"Skipped outbound call while slot timeout cooldown clears ({rounded:.1f}s remaining)."
        if is_slot
        else f"Skipped outbound call while pool/bucket cools ({rounded:.1f}s remaining)."
    )
    return {
        **_base_infra_metric(job),
        "skipped_pool_cooling": not is_slot,
        "skipped_slot_timeout_cooling": is_slot,
        "cooldown_remaining_seconds": rounded,
        "cooling_slot_key" if is_slot else "cooling_pool_key": cooling_key,
        "failure_reason": "skipped_slot_timeout_cooling" if is_slot else "skipped_pool_cooling",
        "fault_class": "SKIPPED_SLOT_TIMEOUT_COOLING" if is_slot else "SKIPPED_POOL_COOLING",
        "last_error_reason": msg,
        "reward_signal": None,
    }


def check_job_pool_cooldown(
    active: Mapping[str, Any],
    slot_id: str,
    d_ovr: Mapping[str, Any] | None,
    ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return a pool or slot-timeout cooldown skip metric when an active cooldown is open."""
    if "cooldown_skip_threshold_seconds" in ctx:
        raw_t = ctx.get("cooldown_skip_threshold_seconds")
        if (
            raw_t is None
            or isinstance(raw_t, bool)
            or not isinstance(raw_t, int | float)
            or float(raw_t) < 0
        ):
            return None
        threshold = float(raw_t)
    else:
        threshold = 0.0 if DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS >= 0 else 0.0
    if slot_id in (ctx.get("local_slot_set") or set()):
        return None
    slot_entry = find_catalog_slot_entry(ctx.get("models_catalog"), slot_id)
    if slot_entry is None:
        return None
    sec_ovr = (
        str(d_ovr.get("secret_ref") or "").strip() or None if isinstance(d_ovr, Mapping) else None
    )
    ep_ovr = (
        str(d_ovr.get("endpoint_url") or "").strip() or None if isinstance(d_ovr, Mapping) else None
    )
    up_ovr = (
        str(active.get("upstream_model_override") or "").strip()
        or (str(d_ovr.get("upstream_model") or "").strip() if isinstance(d_ovr, Mapping) else "")
        or None
    )
    rem, ckey, scope = peek_slot_cooldown_detail(
        slot_entry,
        governor=ctx.get("quota_governor"),
        secret_ref_override=sec_ovr,
        endpoint_url_override=ep_ovr,
        upstream_model_override=up_ovr,
    )
    if rem > threshold:
        return build_skipped_cooling_metric(active, rem, ckey, cooldown_scope=scope or "pool")
    return None


__all__ = [
    "build_checker_unavailable_metric",
    "build_skipped_cooling_metric",
    "build_timeout_metric",
    "check_job_pool_cooldown",
    "find_catalog_slot_entry",
    "long_cooling_slot_ids",
    "provider_models_from_cache",
]
