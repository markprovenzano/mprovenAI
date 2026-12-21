"""Thin facade for the catalog-driven quota and concurrency governor."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from adapters.contracts import ModelInvocationRequest
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.hooks import (
    QuotaObservationHook,
    clear_quota_observation_hooks,
    register_quota_observation_hook,
)
from adapters.quota_parts.integration import (
    execute_governed_http,
    latest_quota_observation,
    note_exchange_tokens,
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
    """Attach a quota snapshot when at least one bucket or pool is active."""
    snapshot = quota_status_snapshot()
    if int(snapshot.get("active_buckets") or 0) > 0 or int(snapshot.get("active_pools") or 0) > 0:
        report["quota_governor"] = snapshot


def _visible_summary_buckets(buckets: list[Any]) -> list[Mapping[str, Any]]:
    """Keep current-catalog buckets and non-catalog buckets that are still cooling down."""
    catalog_keys = current_catalog_bucket_keys()
    return [
        item
        for item in buckets
        if isinstance(item, Mapping) and bucket_matches_summary(item, catalog_keys)
    ]


def _append_slot_cooldowns(lines: list[str], slots: Any) -> None:
    """Append up to two open slot-cooldown rows."""
    if not isinstance(slots, list):
        return
    for item in slots[:2]:
        if not isinstance(item, Mapping) or float(item.get("cooldown_seconds") or 0) <= 0:
            continue
        fault_key = item.get("fault_key", "slot")
        lines.append(f"- slot {fault_key}: cooldown_s={item.get('cooldown_seconds', 0)}")


def _append_pool_lines(lines: list[str], pools: Any) -> None:
    """Append up to three active shared provider pool rows."""
    if not isinstance(pools, list):
        return
    for item in pools[:3]:
        if not isinstance(item, Mapping):
            continue
        members = item.get("member_slots")
        member_count = len(members) if isinstance(members, list) else 0
        lines.append(
            f"- pool {item.get('pool_key', 'pool')}: concurrency={item.get('concurrency', 0)} "
            f"slots={member_count} source={item.get('quota_source', 'catalog_fallback')} "
            f"cooldown_s={item.get('cooldown_seconds', 0)}"
        )


def format_quota_governor_lines(payload: Mapping[str, Any] | None) -> list[str]:
    """Render a compact quota-governor status block from a report snapshot."""
    if not isinstance(payload, Mapping):
        return []
    buckets = payload.get("buckets")
    pools = payload.get("pools")
    visible = _visible_summary_buckets(buckets) if isinstance(buckets, list) else []
    has_pools = isinstance(pools, list) and bool(pools)
    if not visible and not has_pools:
        return []
    lines = ["Quota governor:"]
    for item in visible[:4]:
        lines.append(
            f"- {item.get('bucket_key', 'bucket')}: concurrency={item.get('concurrency', 0)} "
            f"source={item.get('quota_source', 'catalog_fallback')} "
            f"cooldown_s={item.get('cooldown_seconds', 0)}"
        )
    _append_pool_lines(lines, pools)
    _append_slot_cooldowns(lines, payload.get("slot_cooldowns"))
    return lines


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
    "AimdPolicy",
    "DEFAULT_QUOTA_STATE_PATH",
    "resolve_quota_state_path",
    "QuotaGovernor",
    "QuotaObservationHook",
    "attach_quota_status",
    "clear_policy_cache",
    "clear_quota_observation_hooks",
    "format_quota_governor_lines",
    "latest_quota_observation",
    "load_active_aimd_policy",
    "quota_status_snapshot",
    "record_exchange_tokens",
    "register_quota_observation_hook",
    "reset_shared_governor",
    "run_governed_http",
    "shared_governor",
]
