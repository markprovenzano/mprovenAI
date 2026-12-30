"""Atomic, redacted persistence for runtime quota governor state."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.quota_parts.buckets import BucketState, derive_bucket_key, safe_bucket_token
from adapters.quota_parts.cooldown_decay import effective_decayed_cooldown_seconds
from adapters.quota_parts.windows import (
    deserialize_window_trackers,
    expire_stale_headroom_fields,
    serialize_window_trackers,
    shortest_window_seconds,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_QUOTA_STATE_PATH = Path("ledger/quota_state.json")
QUOTA_STATE_ENV = "MPROVEN_QUOTA_STATE_PATH"


def empty_quota_state() -> dict[str, Any]:
    """Return a fresh quota-state document."""
    return {"version": 1, "buckets": {}, "pools": {}, "slot_cooldowns": {}}


def load_quota_state(path: Path) -> dict[str, Any]:
    """Load quota state from ``path``, pruning legacy pools for per-model/unlimited providers."""
    if not path.is_file():
        return empty_quota_state()
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty_quota_state()
    if not isinstance(parsed, Mapping) or not isinstance(parsed.get("buckets"), Mapping):
        return empty_quota_state()
    from adapters.quota_parts.slot_faults import prune_legacy_per_model_pools  # noqa: PLC0415

    slots = parsed.get("slot_cooldowns")
    return {
        "version": 1,
        "buckets": dict(parsed["buckets"]),
        "pools": prune_legacy_per_model_pools(parsed.get("pools")),
        "slot_cooldowns": dict(slots) if isinstance(slots, Mapping) else {},
    }


def resolve_quota_state_path(explicit: Path | None = None) -> Path:
    """Return the quota state path, isolating unit tests from the live ledger file."""
    if explicit is not None:
        return explicit
    override = os.environ.get(QUOTA_STATE_ENV, "").strip()
    if override:
        return Path(override)
    if "unittest" in sys.modules:
        return Path(tempfile.gettempdir()) / f"mproven-quota-state.{os.getpid()}.json"
    return DEFAULT_QUOTA_STATE_PATH


def atomic_write_quota_state(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically replace ``path`` with a secret-and-PII-redacted JSON document."""
    path.parent.mkdir(parents=True, exist_ok=True)
    redacted = redact_payload_values(dict(payload), redact_pii=True)
    text = json.dumps(redacted, indent=2, sort_keys=True) + "\n"
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def persisted_bucket(bucket: BucketState) -> dict[str, Any]:
    """Return the durable fields of one bucket, excluding in-flight permits."""
    return {
        "concurrency": bucket.concurrency,
        "cooldown_until": bucket.cooldown_until,
        "header_reset_until": bucket.header_reset_until,
        "requests_used": bucket.requests_used,
        "tokens_used": bucket.tokens_used,
        "window_started": bucket.window_started,
        "quota_source": bucket.quota_source,
        "rpm_limit": bucket.rpm_limit,
        "tpm_limit": bucket.tpm_limit,
        "daily_request_limit": bucket.daily_request_limit,
        "min_interval_seconds": bucket.min_interval_seconds,
        "limit_requests": bucket.limit_requests,
        "limit_tokens": bucket.limit_tokens,
        "remaining_requests": bucket.remaining_requests,
        "remaining_tokens": bucket.remaining_tokens,
        "headroom_observed_at": bucket.headroom_observed_at,
        "headroom_reset_at": bucket.headroom_reset_at,
        "windows": serialize_window_trackers(bucket.windows),
        "success_count": bucket.success_count,
        "pressure_count": bucket.pressure_count,
        "consecutive_pressure": bucket.consecutive_pressure,
        "quota_cap_scope": bucket.quota_cap_scope,
    }


def bucket_from_stored(raw: Mapping[str, Any], minimum: int) -> BucketState:
    """Rebuild a bucket from a redacted quota-state object."""
    source = str(raw.get("quota_source") or "catalog_fallback")
    if source not in {"provider_header", "catalog_fallback"}:
        source = "catalog_fallback"
    return BucketState(
        concurrency=max(minimum, _stored_int(raw, "concurrency", minimum)),
        cooldown_until=_stored_float(raw, "cooldown_until"),
        header_reset_until=_stored_float(raw, "header_reset_until"),
        requests_used=max(0, _stored_int(raw, "requests_used", 0)),
        tokens_used=max(0, _stored_int(raw, "tokens_used", 0)),
        window_started=_stored_float(raw, "window_started"),
        quota_source=source,
        rpm_limit=_optional_int(raw.get("rpm_limit")),
        tpm_limit=_optional_int(raw.get("tpm_limit")),
        daily_request_limit=_optional_int(raw.get("daily_request_limit")),
        min_interval_seconds=max(0.0, _stored_float(raw, "min_interval_seconds")),
        limit_requests=_optional_int(raw.get("limit_requests")),
        limit_tokens=_optional_int(raw.get("limit_tokens")),
        remaining_requests=_optional_int(raw.get("remaining_requests")),
        remaining_tokens=_optional_int(raw.get("remaining_tokens")),
        headroom_observed_at=max(0.0, _stored_float(raw, "headroom_observed_at")),
        headroom_reset_at=max(0.0, _stored_float(raw, "headroom_reset_at")),
        windows=deserialize_window_trackers(raw.get("windows")),
        success_count=max(0, _stored_int(raw, "success_count", 0)),
        pressure_count=max(0, _stored_int(raw, "pressure_count", 0)),
        consecutive_pressure=max(0, _stored_int(raw, "consecutive_pressure", 0)),
        quota_cap_scope=_optional_str(raw.get("quota_cap_scope")),
    )


def _optional_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _stored_int(raw: Mapping[str, Any], key: str, default: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def current_catalog_bucket_keys(
    models_catalog: Mapping[str, Any] | None = None,
) -> set[str]:
    """Return bucket keys derived from the live model catalog."""
    payload = models_catalog
    if payload is None:
        loaded, err = load_catalog_payload(Path("catalogs/models.json"))
        payload = loaded if err is None and isinstance(loaded, dict) else None
    models = payload.get("models") if isinstance(payload, Mapping) else None
    if not isinstance(models, Sequence) or isinstance(models, str | bytes):
        return set()
    keys: set[str] = set()
    for model in models:
        if not isinstance(model, Mapping):
            continue
        endpoint = model.get("endpoint_url")
        secret = model.get("secret_ref")
        explicit = model.get("quota_bucket_key")
        keys.add(
            derive_bucket_key(
                provider=str(model.get("provider") or ""),
                endpoint_url=endpoint if isinstance(endpoint, str) else None,
                secret_ref=secret if isinstance(secret, str) else None,
                quota_bucket_key=explicit if isinstance(explicit, str) else None,
            )
        )
    return keys


def bucket_matches_summary(item: Mapping[str, Any], catalog_keys: set[str]) -> bool:
    """Keep current-catalog buckets, and non-catalog buckets only while they cool down."""
    key = str(item.get("bucket_key") or "").strip()
    if key and key in catalog_keys:
        return True
    try:
        return float(item.get("cooldown_seconds") or 0) > 0
    except (TypeError, ValueError):
        return False


def public_bucket_snapshot(key: str, bucket: BucketState, now: float) -> dict[str, Any]:
    """Build one redacted public bucket status row after expiring stale headroom."""
    expire_stale_headroom_fields(
        bucket, now, default_window_seconds=shortest_window_seconds(bucket.windows)
    )
    cool = effective_decayed_cooldown_seconds(bucket, now=now)
    return {
        "bucket_key": key,
        "concurrency": bucket.concurrency,
        "in_flight": bucket.in_flight,
        "cooldown_seconds": round(cool, 3),
        "quota_source": bucket.quota_source,
        "rpm_limit": bucket.rpm_limit,
        "tpm_limit": bucket.tpm_limit,
        "daily_request_limit": bucket.daily_request_limit,
        "min_interval_seconds": bucket.min_interval_seconds,
        "remaining_requests": bucket.remaining_requests,
        "remaining_tokens": bucket.remaining_tokens,
        "headroom_observed_at": bucket.headroom_observed_at,
        "headroom_reset_at": bucket.headroom_reset_at,
        "windows": serialize_window_trackers(bucket.windows),
        "success_count": bucket.success_count,
        "pressure_count": bucket.pressure_count,
        "consecutive_pressure": bucket.consecutive_pressure,
        "quota_cap_scope": bucket.quota_cap_scope,
    }


def build_governor_status(
    buckets: Mapping[str, BucketState], pools: Any, slots: Any, now: float
) -> dict[str, Any]:
    """Build the public redacted status snapshot for ``QuotaGovernor``."""
    bucket_rows = [public_bucket_snapshot(k, b, now) for k, b in sorted(buckets.items())]
    pool_rows, slot_rows = pools.public_snapshot(now), slots.snapshot(now)
    return {
        "active_buckets": len(bucket_rows),
        "buckets": bucket_rows,
        "active_pools": len(pool_rows),
        "pools": pool_rows,
        "slot_cooldowns": slot_rows,
    }


def persist_governor_state(
    state_path: Path | None,
    buckets: Mapping[str, BucketState],
    pools: Any,
    slots: Any,
) -> None:
    """Persist explicit test-path state while keeping legacy ``ledger/quota_state.json`` retired."""
    if state_path is None or state_path.resolve() == DEFAULT_QUOTA_STATE_PATH.resolve():
        return
    atomic_write_quota_state(
        state_path,
        {
            "version": 1,
            "buckets": {k: persisted_bucket(b) for k, b in buckets.items()},
            "pools": pools.export_state(),
            "slot_cooldowns": slots.export_state(),
        },
    )


def restore_governor_state(
    state_path: Path | None,
    pools: Any,
    slots: Any,
    min_concurrency: int,
    *,
    now: float | None = None,
) -> dict[str, BucketState]:
    """Restore persisted buckets, shared pools, and slot cooldowns when an explicit path is set."""
    if state_path is None:
        return {}
    stored = load_quota_state(state_path)
    raw_buckets = stored.get("buckets")
    buckets: dict[str, BucketState] = {}
    if isinstance(raw_buckets, Mapping):
        for k, raw in raw_buckets.items():
            if not isinstance(raw, Mapping):
                continue
            bucket = bucket_from_stored(raw, min_concurrency)
            if now is not None:
                expire_stale_headroom_fields(
                    bucket, now, default_window_seconds=shortest_window_seconds(bucket.windows)
                )
            buckets[str(k)] = bucket
    pools.load_state(stored.get("pools"), min_concurrency, now=now)
    slots.load_state(stored.get("slot_cooldowns"))
    return buckets


def pool_state_from_stored(
    value: Mapping[str, Any], *, min_concurrency: int, cap: int | None
) -> dict[str, Any]:
    """Normalize persisted shared-pool fields for ``PoolState`` reconstruction."""
    src = str(value.get("quota_source") or "catalog_fallback")
    source = src if src in {"provider_header", "catalog_fallback"} else "catalog_fallback"
    raw_slots = value.get("member_slots")
    slots = (
        {safe_bucket_token(str(s)) for s in raw_slots if str(s).strip()}
        if isinstance(raw_slots, Sequence) and not isinstance(raw_slots, str | bytes)
        else set()
    )
    stored_c = max(min_concurrency, _stored_int(value, "concurrency", min_concurrency))
    return {
        "concurrency": min(stored_c, cap) if cap is not None else stored_c,
        "cooldown_until": _stored_float(value, "cooldown_until"),
        "header_reset_until": _stored_float(value, "header_reset_until"),
        "requests_used": max(0, _stored_int(value, "requests_used", 0)),
        "tokens_used": max(0, _stored_int(value, "tokens_used", 0)),
        "window_started": _stored_float(value, "window_started"),
        "quota_source": source,
        "effective_rpm_limit": _optional_int(value.get("effective_rpm_limit")),
        "effective_tpm_limit": _optional_int(value.get("effective_tpm_limit")),
        "effective_daily_limit": _optional_int(value.get("effective_daily_limit")),
        "min_interval_seconds": max(0.0, _stored_float(value, "min_interval_seconds")),
        "observed_rpm_ceiling": _optional_int(value.get("observed_rpm_ceiling")),
        "remaining_requests": _optional_int(value.get("remaining_requests")),
        "remaining_tokens": _optional_int(value.get("remaining_tokens")),
        "headroom_observed_at": max(0.0, _stored_float(value, "headroom_observed_at")),
        "headroom_reset_at": max(0.0, _stored_float(value, "headroom_reset_at")),
        "windows": deserialize_window_trackers(value.get("windows")),
        "member_slots": slots,
        "success_count": max(0, _stored_int(value, "success_count", 0)),
        "pressure_count": max(0, _stored_int(value, "pressure_count", 0)),
        "consecutive_pressure": max(0, _stored_int(value, "consecutive_pressure", 0)),
        "quota_cap_scope": _optional_str(value.get("quota_cap_scope")),
        "concurrency_cap": cap,
    }


def _stored_float(raw: Mapping[str, Any], key: str) -> float:
    value = raw.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value)
