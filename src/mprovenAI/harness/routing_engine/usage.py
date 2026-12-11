"""Usage snapshot cloning and catalog-driven slot cooldown updates."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from mprovenAI.harness.routing_engine.constants import (
    DEFAULT_OFFLINE_COOLDOWN_SECONDS,
    DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS,
    _is_non_negative_int,
    _is_number,
)


def _compute_usage_headroom_ratio(usage_snapshot: Mapping[str, Any] | None) -> float:
    """Compute normalized remaining quota headroom ratio in [0.0, 1.0]."""
    if not isinstance(usage_snapshot, Mapping):
        return 1.0
    explicit = usage_snapshot.get("quota_headroom_ratio")
    if _is_number(explicit):
        return max(0.0, min(1.0, float(explicit)))
    remaining = usage_snapshot.get("remaining_budget_usd")
    period = usage_snapshot.get("period_budget_usd")
    if _is_number(remaining) and _is_number(period) and float(period) > 0:
        return max(0.0, min(1.0, float(remaining) / float(period)))
    return 1.0


def _index_usage_models(
    usage_snapshot: Mapping[str, Any] | None,
) -> dict[str, Mapping[str, Any]]:
    """Index per-slot usage readings by ``model_id``."""
    if not isinstance(usage_snapshot, Mapping):
        return {}
    raw = usage_snapshot.get("models")
    if not isinstance(raw, list):
        return {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for entry in raw:
        if isinstance(entry, Mapping):
            model_id = entry.get("model_id")
            if isinstance(model_id, str) and model_id.strip():
                indexed[model_id.strip()] = entry
    return indexed


def _parse_utc_timestamp(value: Any) -> datetime:
    """Parse an ISO-8601 UTC timestamp string or default to current UTC time."""
    if isinstance(value, str) and value.strip():
        cleaned = value.strip()
        if cleaned.endswith("Z"):
            cleaned = f"{cleaned[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(cleaned)
            return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _format_utc_timestamp(moment: datetime) -> str:
    """Format a timezone-aware datetime into ISO-8601 UTC string with trailing Z."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clone_usage_snapshot(
    usage_snapshot: Mapping[str, Any] | None,
    *,
    now_iso: str,
) -> dict[str, Any]:
    """Return an isolated schema-valid copy of ``usage_snapshot`` without mutating caller input."""
    if not isinstance(usage_snapshot, Mapping):
        return {
            "snapshot_at_utc": now_iso,
            "scope": "workspace",
            "remaining_budget_usd": 0.0,
            "period_budget_usd": 0.0,
            "quota_headroom_ratio": 1.0,
            "models": [],
            "schema_maturity": "provisional",
        }
    raw_models = usage_snapshot.get("models")
    cloned_models = (
        [dict(entry) for entry in raw_models if isinstance(entry, Mapping)]
        if isinstance(raw_models, list)
        else []
    )
    cloned: dict[str, Any] = {
        **usage_snapshot,
        "snapshot_at_utc": str(usage_snapshot.get("snapshot_at_utc") or now_iso),
        "scope": str(usage_snapshot.get("scope") or "workspace"),
        "remaining_budget_usd": float(usage_snapshot.get("remaining_budget_usd", 0.0)),
        "period_budget_usd": float(usage_snapshot.get("period_budget_usd", 0.0)),
        "models": cloned_models,
    }
    return cloned


def _find_or_create_slot_entry(
    models_list: list[dict[str, Any]],
    model_id: str,
) -> dict[str, Any]:
    """Locate an existing per-slot usage dict by ``model_id`` or append a healthy entry."""
    for entry in models_list:
        if str(entry.get("model_id", "")).strip() == model_id:
            return entry
    created: dict[str, Any] = {"model_id": model_id, "health_status": "healthy"}
    models_list.append(created)
    return created


def _apply_slot_failure_update(
    slot: dict[str, Any],
    *,
    failure_id: str,
    policy: Mapping[str, Any],
    now_dt: datetime,
    retry_after_seconds: int | None,
) -> None:
    """Update a single slot's health and cooldown metadata from a catalog failure_id."""
    if failure_id == "rate_limit_exceeded":
        slot["health_status"] = "rate_limited"
        slot["remaining_rpm"] = 0
        default_cd = max(
            0,
            int(policy.get("rate_limit_cooldown_seconds", DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS)),
        )
        cooldown_sec = (
            retry_after_seconds
            if (_is_non_negative_int(retry_after_seconds) and retry_after_seconds > 0)
            else default_cd
        )
        if cooldown_sec > 0:
            slot["cooldown_until_utc"] = _format_utc_timestamp(
                now_dt + timedelta(seconds=cooldown_sec)
            )
        return

    offline_cd = max(
        0,
        int(policy.get("offline_cooldown_seconds", DEFAULT_OFFLINE_COOLDOWN_SECONDS)),
    )
    if failure_id == "provider_timeout" and bool(policy.get("mark_degraded_on_timeout", True)):
        slot["health_status"] = "degraded"
        return

    slot["health_status"] = "unavailable"
    if offline_cd > 0:
        slot["cooldown_until_utc"] = _format_utc_timestamp(now_dt + timedelta(seconds=offline_cd))


def _apply_slot_success_update(
    snapshot: dict[str, Any],
    slot: dict[str, Any],
    *,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
) -> None:
    """Update slot health, token counters, and remaining budget after a successful invocation."""
    slot["health_status"] = "healthy"
    slot["cooldown_until_utc"] = None
    if _is_non_negative_int(slot.get("remaining_rpm")):
        slot["remaining_rpm"] = max(0, int(slot["remaining_rpm"]) - 1)
    total_tokens = max(0, int(input_tokens)) + max(0, int(output_tokens))
    if total_tokens > 0:
        for field_name in ("remaining_tpm", "remaining_daily_tokens"):
            current = slot.get(field_name)
            if _is_non_negative_int(current):
                slot[field_name] = max(0, int(current) - total_tokens)
    if cost_usd > 0 and _is_number(snapshot.get("remaining_budget_usd")):
        remaining = round(max(0.0, float(snapshot["remaining_budget_usd"]) - float(cost_usd)), 8)
        snapshot["remaining_budget_usd"] = remaining
        period = snapshot.get("period_budget_usd")
        if _is_number(period) and float(period) > 0:
            snapshot["quota_headroom_ratio"] = round(
                max(0.0, min(1.0, remaining / float(period))),
                6,
            )


def apply_usage_snapshot_update(  # noqa: PLR0913
    usage_snapshot: Mapping[str, Any] | None,
    *,
    model_id: str,
    failure_id: str | None = None,
    usage_update_policy: Mapping[str, Any] | None = None,
    now_utc: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    retry_after_seconds: int | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Apply catalog-driven live health/quota updates to a cloned ``usage_snapshot``."""
    clean_model_id = model_id.strip() if isinstance(model_id, str) else ""
    policy = usage_update_policy if isinstance(usage_update_policy, Mapping) else {}
    mode = str(policy.get("mode", "none")).strip().lower()
    now_dt = (
        _parse_utc_timestamp(now_utc)
        if now_utc is not None
        else (
            _parse_utc_timestamp(usage_snapshot.get("snapshot_at_utc"))
            if isinstance(usage_snapshot, Mapping)
            and isinstance(usage_snapshot.get("snapshot_at_utc"), str)
            and str(usage_snapshot.get("snapshot_at_utc")).strip()
            else datetime.now(UTC)
        )
    )
    now_iso = _format_utc_timestamp(now_dt)

    if mode == "none" or not clean_model_id:
        if usage_snapshot is None:
            return None, False
        return _clone_usage_snapshot(usage_snapshot, now_iso=now_iso), False

    updated = _clone_usage_snapshot(usage_snapshot, now_iso=now_iso)
    if now_utc is not None:
        updated["snapshot_at_utc"] = now_iso
    models_list: list[dict[str, Any]] = updated["models"]
    slot = _find_or_create_slot_entry(models_list, clean_model_id)
    clean_failure = failure_id.strip() if isinstance(failure_id, str) and failure_id.strip() else ""
    if clean_failure:
        _apply_slot_failure_update(
            slot,
            failure_id=clean_failure,
            policy=policy,
            now_dt=now_dt,
            retry_after_seconds=retry_after_seconds,
        )
    else:
        _apply_slot_success_update(
            updated,
            slot,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
        )
    return updated, True
