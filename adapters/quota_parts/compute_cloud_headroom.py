"""Live pool headroom ratios from provider headers, rolling windows, and leases."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from adapters.model_check_parts.model_lineage import is_local_runtime_host
from adapters.quota_parts.admission_types import slot_identity
from adapters.quota_parts.compute_cloud_policy import clamp_ratio


def _opt_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return float(raw)


def _opt_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw


def _ratio(remaining: float | None, limit: float | None) -> float | None:
    if remaining is None or limit is None or limit <= 0.0:
        return None
    return clamp_ratio(remaining / limit)


def _window_headroom(row: Mapping[str, Any], slot: Mapping[str, Any]) -> float | None:
    windows = row.get("windows")
    ratios: list[float] = []
    if isinstance(windows, list):
        for item in windows:
            if not isinstance(item, Mapping):
                continue
            req_lim = _opt_int(item.get("request_limit"))
            tok_lim = _opt_int(item.get("token_limit"))
            used_req = _opt_int(item.get("requests_used")) or 0
            used_tok = _opt_int(item.get("tokens_used")) or 0
            if req_lim:
                ratios.append(clamp_ratio(1.0 - (used_req / float(req_lim))))
            if tok_lim:
                ratios.append(clamp_ratio(1.0 - (used_tok / float(tok_lim))))
    rpm = _opt_int(slot.get("rpm_limit")) or _opt_int(row.get("rpm_limit"))
    rpd = _opt_int(slot.get("daily_request_limit")) or _opt_int(row.get("daily_request_limit"))
    used = _opt_int(row.get("requests_used"))
    if rpm and used is not None:
        ratios.append(clamp_ratio(1.0 - (used / float(rpm))))
    if rpd and used is not None:
        ratios.append(clamp_ratio(1.0 - (used / float(rpd))))
    return min(ratios) if ratios else None


def _lease_scale(ratio: float, in_flight: int) -> float:
    active = max(0, int(in_flight))
    return clamp_ratio(ratio / float(1 + active))


def cooling_seconds(row: Mapping[str, Any] | None, now: float | None = None) -> float:
    """Return open cooldown seconds from a status row or persisted epoch timestamps."""
    if not isinstance(row, Mapping):
        return 0.0
    if "cooldown_seconds" in row:
        return max(0.0, _opt_float(row.get("cooldown_seconds")) or 0.0)
    moment = time.time() if now is None else float(now)
    until = max(
        _opt_float(row.get("cooldown_until")) or 0.0,
        _opt_float(row.get("header_reset_until")) or 0.0,
    )
    return max(0.0, until - moment)


def local_headroom_ratio(*, cooling: bool, active_leases: int) -> float:
    """Return healthy local GPU headroom scaled smoothly by active local leases."""
    if cooling:
        return 0.0
    return _lease_scale(1.0, active_leases)


def cloud_headroom_ratio(
    row: Mapping[str, Any] | None,
    slot: Mapping[str, Any],
    *,
    in_flight: int = 0,
    now: float | None = None,
) -> float:
    """Derive cloud pool headroom from provider headers, else rolling windows versus caps."""
    if cooling_seconds(row, now=now) > 0.0:
        return 0.0
    src = row if isinstance(row, Mapping) else {}
    header_ratios = [
        item
        for item in (
            _ratio(
                _opt_float(src.get("remaining_requests")), _opt_float(src.get("limit_requests"))
            ),
            _ratio(_opt_float(src.get("remaining_tokens")), _opt_float(src.get("limit_tokens"))),
            _ratio(
                _opt_float(src.get("remaining_requests")),
                _opt_float(src.get("rpm_limit") or slot.get("rpm_limit")),
            ),
            _ratio(
                _opt_float(src.get("remaining_tokens")),
                _opt_float(src.get("tpm_limit") or slot.get("tpm_limit")),
            ),
        )
        if item is not None
    ]
    if header_ratios:
        return _lease_scale(min(header_ratios), in_flight or int(src.get("in_flight") or 0))
    windowed = _window_headroom(src, slot)
    if windowed is None:
        return _lease_scale(1.0, in_flight or int(src.get("in_flight") or 0))
    return _lease_scale(windowed, in_flight or int(src.get("in_flight") or 0))


def _lease_count(leases: Mapping[str, Any] | None, group: str, key: str) -> int:
    table = leases.get(group) if isinstance(leases, Mapping) else None
    return int(table.get(key) or 0) if isinstance(table, Mapping) else 0


def slot_headroom_ratio(
    entry: Mapping[str, Any],
    quota_rows: Mapping[str, Mapping[str, Any]],
    leases: Mapping[str, Any] | None = None,
    *,
    now: float | None = None,
) -> float:
    """Return live headroom for one catalog slot from quota rows and active leases."""
    ident = slot_identity(entry)
    gov_pool = ident["governor_pool_key"] if "governor_pool_key" in ident else ident["pool_key"]
    pool_row = (quota_rows.get(gov_pool) if gov_pool else None) or quota_rows.get(
        ident["bucket_key"]
    )
    cooling = cooling_seconds(pool_row, now=now) > 0.0
    local = ident["is_local"] or is_local_runtime_host(
        ident["provider"], slot_id=ident["slot_id"], endpoint_url=ident["endpoint_url"]
    )
    if local:
        return local_headroom_ratio(
            cooling=cooling, active_leases=_lease_count(leases, "active_host_leases", ident["host"])
        )
    return cloud_headroom_ratio(
        pool_row,
        entry,
        in_flight=_lease_count(leases, "active_pool_leases", ident["pool_key"]),
        now=now,
    )


def index_quota_rows(quota_state: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Index governor or persisted quota rows by bucket and pool key."""
    indexed: dict[str, dict[str, Any]] = {}
    if not isinstance(quota_state, Mapping):
        return indexed
    for collection, key_name in (("buckets", "bucket_key"), ("pools", "pool_key")):
        rows = quota_state.get(collection)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, Mapping) and (key := str(row.get(key_name) or "").strip()):
                    indexed[key] = dict(row)
        elif isinstance(rows, Mapping):
            for key, row in rows.items():
                if isinstance(row, Mapping) and str(key).strip():
                    indexed[str(key).strip()] = dict(row)
    return indexed


__all__ = [
    "cloud_headroom_ratio",
    "cooling_seconds",
    "index_quota_rows",
    "local_headroom_ratio",
    "slot_headroom_ratio",
]
