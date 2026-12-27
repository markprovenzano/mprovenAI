"""Thin facade for the catalog-driven quota and concurrency governor."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from adapters.contracts import ModelInvocationRequest
from adapters.quota_parts.admission import (
    AdmissionDecision,
    AdmissionPolicy,
    RollingOutcomeWindow,
    TelemetryAdmissionController,
    classify_fault_scope,
    load_admission_policy,
)
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.hooks import (
    QuotaObservationHook,
    clear_quota_observation_hooks,
    register_quota_observation_hook,
)
from adapters.quota_parts.integration import (
    DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS,
    execute_governed_http,
    latest_quota_observation,
    note_exchange_tokens,
    peek_slot_cooldown_seconds,
)
from adapters.quota_parts.integration import (
    peek_slot_cooldown_detail as _peek_slot_cooldown_detail,
)
from adapters.quota_parts.policy import AimdPolicy, clear_policy_cache, load_active_aimd_policy
from adapters.quota_parts.state import (
    DEFAULT_QUOTA_STATE_PATH,
    bucket_matches_summary,
    current_catalog_bucket_keys,
    resolve_quota_state_path,
)

if TYPE_CHECKING:
    from adapters.transport_parts.constants import HttpTransportResponse


class _SharedGovernor:
    """Process-wide governor slot so consecutive runs share cooldown state."""

    governor: QuotaGovernor | None = None
    guard = threading.Lock()


def shared_governor() -> QuotaGovernor:
    """Return the process-wide governor, reloading redacted ledger state on first use."""
    with _SharedGovernor.guard:
        if _SharedGovernor.governor is None:
            _SharedGovernor.governor = QuotaGovernor(
                load_active_aimd_policy(),
                state_path=resolve_quota_state_path(),
                trickle_enabled="unittest" not in sys.modules,
            )
        return _SharedGovernor.governor


def reset_shared_governor(governor: QuotaGovernor | None = None) -> None:
    """Replace the process-wide governor. Isolated tests pass a private instance or None."""
    with _SharedGovernor.guard:
        _SharedGovernor.governor = governor


def quota_status_snapshot() -> dict[str, Any]:
    """Return the shared governor's public bucket snapshot."""
    return shared_governor().status()


def attach_quota_status(report: dict[str, Any]) -> None:
    """Attach a quota snapshot when at least one bucket, pool, or cooldown is active."""
    snapshot = quota_status_snapshot()
    if (
        int(snapshot.get("active_buckets") or 0) > 0
        or int(snapshot.get("active_pools") or 0) > 0
        or bool(snapshot.get("slot_cooldowns"))
    ):
        report["quota_governor"] = snapshot


def _cooldown_sort_key(item: Mapping[str, Any], key_field: str) -> tuple[int, str]:
    try:
        is_hot = float(item.get("cooldown_seconds") or 0) > 0
    except (TypeError, ValueError):
        is_hot = False
    return (0 if is_hot else 1, str(item.get(key_field) or ""))


def _visible_summary_buckets(buckets: list[Any]) -> list[Mapping[str, Any]]:
    """Keep current-catalog buckets and non-catalog buckets that are still cooling down."""
    catalog_keys = current_catalog_bucket_keys()
    visible = [
        item
        for item in buckets
        if isinstance(item, Mapping) and bucket_matches_summary(item, catalog_keys)
    ]
    return sorted(visible, key=lambda item: _cooldown_sort_key(item, "bucket_key"))


def _append_slot_cooldowns(lines: list[str], slots: Any) -> None:
    """Append every open slot-cooldown row."""
    if not isinstance(slots, list):
        return
    for item in sorted(
        (s for s in slots if isinstance(s, Mapping)),
        key=lambda entry: str(entry.get("fault_key") or ""),
    ):
        if float(item.get("cooldown_seconds") or 0) <= 0:
            continue
        fault_key = item.get("fault_key", "slot")
        lines.append(f"- slot {fault_key}: cooldown_s={item.get('cooldown_seconds', 0)}")


def _append_pool_lines(lines: list[str], pools: Any) -> None:
    """Append every hot or active shared provider pool row without silent truncation."""
    if not isinstance(pools, list):
        return
    ordered = sorted(
        (p for p in pools if isinstance(p, Mapping)),
        key=lambda item: _cooldown_sort_key(item, "pool_key"),
    )
    for item in ordered:
        members = item.get("member_slots")
        member_count = len(members) if isinstance(members, list) else 0
        lines.append(
            f"- pool {item.get('pool_key', 'pool')}: concurrency={item.get('concurrency', 0)} "
            f"slots={member_count} source={item.get('quota_source', 'catalog_fallback')} "
            f"cooldown_s={item.get('cooldown_seconds', 0)}"
        )


def format_quota_governor_lines(payload: Mapping[str, Any] | None) -> list[str]:
    """Render every hot or active bucket, shared pool, and open slot cooldown from the run."""
    if not isinstance(payload, Mapping):
        return []
    buckets = payload.get("buckets")
    pools = payload.get("pools")
    slot_cooldowns = payload.get("slot_cooldowns")
    visible = _visible_summary_buckets(buckets) if isinstance(buckets, list) else []
    has_pools = isinstance(pools, list) and any(isinstance(p, Mapping) for p in pools)
    has_slot_cools = isinstance(slot_cooldowns, list) and any(
        isinstance(s, Mapping) and float(s.get("cooldown_seconds") or 0) > 0 for s in slot_cooldowns
    )
    if not visible and not has_pools and not has_slot_cools:
        return []
    lines = ["Quota governor:"]
    for item in visible:
        lines.append(
            f"- {item.get('bucket_key', 'bucket')}: concurrency={item.get('concurrency', 0)} "
            f"source={item.get('quota_source', 'catalog_fallback')} "
            f"cooldown_s={item.get('cooldown_seconds', 0)}"
        )
    _append_pool_lines(lines, pools)
    _append_slot_cooldowns(lines, slot_cooldowns)
    return lines


def peek_slot_cooldown_detail(  # noqa: PLR0913
    slot: Mapping[str, Any],
    *,
    governor: QuotaGovernor | None = None,
    secret_ref_override: str | None = None,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
) -> tuple[float, str, str]:
    """Inspect open cooldown returning ``(remaining_seconds, key, scope)``."""
    active = governor if governor is not None else shared_governor()
    return _peek_slot_cooldown_detail(
        slot,
        governor=active,
        secret_ref_override=secret_ref_override,
        endpoint_url_override=endpoint_url_override,
        upstream_model_override=upstream_model_override,
    )


def peek_slot_cooldown(
    slot: Mapping[str, Any],
    *,
    governor: QuotaGovernor | None = None,
    secret_ref_override: str | None = None,
    endpoint_url_override: str | None = None,
) -> tuple[float, str]:
    """Inspect open cooldown seconds for ``slot`` without sleeping or mutating quota state."""
    active = governor if governor is not None else shared_governor()
    return peek_slot_cooldown_seconds(
        slot,
        governor=active,
        secret_ref_override=secret_ref_override,
        endpoint_url_override=endpoint_url_override,
    )


def run_governed_http(
    request: ModelInvocationRequest,
    call: Callable[[], HttpTransportResponse],
) -> HttpTransportResponse:
    """Execute ``call`` through the shared quota governor."""
    return execute_governed_http(request, call, governor=shared_governor())


def record_exchange_tokens(request: ModelInvocationRequest, tokens: int) -> None:
    """Account parsed tokens on the shared governor for catalog-fallback pacing."""
    note_exchange_tokens(request, tokens, shared_governor())


__all__ = [
    "AdmissionDecision",
    "AdmissionPolicy",
    "AimdPolicy",
    "DEFAULT_QUOTA_STATE_PATH",
    "DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS",
    "QuotaGovernor",
    "QuotaObservationHook",
    "RollingOutcomeWindow",
    "TelemetryAdmissionController",
    "attach_quota_status",
    "classify_fault_scope",
    "clear_policy_cache",
    "clear_quota_observation_hooks",
    "format_quota_governor_lines",
    "latest_quota_observation",
    "load_active_aimd_policy",
    "load_admission_policy",
    "peek_slot_cooldown",
    "peek_slot_cooldown_detail",
    "quota_status_snapshot",
    "record_exchange_tokens",
    "register_quota_observation_hook",
    "reset_shared_governor",
    "resolve_quota_state_path",
    "run_governed_http",
    "shared_governor",
]
