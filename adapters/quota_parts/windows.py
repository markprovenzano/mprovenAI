"""Multi-window quota tracking (1m/5h/24h/unlimited) and headroom-triggered spacing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.quota_parts.headroom import (
    QuotaWindowSpec,
    WindowUsageState,
    deserialize_window_trackers,
    expire_stale_headroom_fields,
    is_persisted_headroom_fresh,
    resolve_headroom_reset_at,
    serialize_window_trackers,
    shortest_window_seconds,
)
from adapters.quota_parts.policy import AimdPolicy

_SECONDS_PER_MINUTE = 60
_SECONDS_PER_DAY = 86_400
_LOW_REMAINING_ABSOLUTE = 2


def _pos_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _tighter(existing: int | None, incoming: int | None) -> int | None:
    if incoming is None:
        return existing
    return incoming if existing is None else min(existing, incoming)


def _parse_explicit_windows(raw_windows: Sequence[Any]) -> tuple[QuotaWindowSpec, ...]:
    merged: dict[int, tuple[int | None, int | None]] = {}
    for item in raw_windows:
        if isinstance(item, QuotaWindowSpec):
            ws, rl, tl = item.window_seconds, item.request_limit, item.token_limit
        elif isinstance(item, Mapping):
            ws = _pos_int(item.get("window_seconds")) or 0
            rl = _pos_int(item.get("request_limit"))
            tl = _pos_int(item.get("token_limit"))
        else:
            continue
        if ws <= 0 or (rl is None and tl is None):
            continue
        prev_r, prev_t = merged.get(ws, (None, None))
        merged[ws] = (_tighter(prev_r, rl), _tighter(prev_t, tl))
    return tuple(
        QuotaWindowSpec(window_seconds=ws, request_limit=rl, token_limit=tl)
        for ws, (rl, tl) in sorted(merged.items())
    )


def _slot_window_defaults(  # noqa: PLR0913
    slot_entry: Mapping[str, Any],
    *,
    quota_windows: Sequence[Any] | None,
    rpm_limit: int | None,
    tpm_limit: int | None,
    daily_request_limit: int | None,
    daily_token_limit: int | None,
) -> tuple[Sequence[Any] | None, int | None, int | None, int | None, int | None]:
    raw_qw = slot_entry.get("quota_windows")
    if (
        quota_windows is None
        and isinstance(raw_qw, Sequence)
        and not isinstance(raw_qw, str | bytes)
    ):
        quota_windows = raw_qw
    qp = slot_entry.get("quota_policy")
    qp_map = qp if isinstance(qp, Mapping) else {}
    return (
        quota_windows,
        rpm_limit if rpm_limit is not None else _pos_int(slot_entry.get("rpm_limit")),
        tpm_limit if tpm_limit is not None else _pos_int(slot_entry.get("tpm_limit")),
        daily_request_limit
        if daily_request_limit is not None
        else _pos_int(qp_map.get("daily_request_limit")),
        daily_token_limit
        if daily_token_limit is not None
        else _pos_int(qp_map.get("daily_token_limit")),
    )


def normalize_quota_windows(  # noqa: PLR0913
    quota_windows: Sequence[Any] | None = None,
    *,
    rpm_limit: int | None = None,
    tpm_limit: int | None = None,
    daily_request_limit: int | None = None,
    daily_token_limit: int | None = None,
    slot_entry: Mapping[str, Any] | None = None,
) -> tuple[QuotaWindowSpec, ...]:
    """Normalize explicit ``quota_windows`` or legacy RPM/TPM/daily limits into window specs."""
    if isinstance(slot_entry, Mapping):
        quota_windows, rpm_limit, tpm_limit, daily_request_limit, daily_token_limit = (
            _slot_window_defaults(
                slot_entry,
                quota_windows=quota_windows,
                rpm_limit=rpm_limit,
                tpm_limit=tpm_limit,
                daily_request_limit=daily_request_limit,
                daily_token_limit=daily_token_limit,
            )
        )
    if quota_windows is not None:
        return _parse_explicit_windows(quota_windows)
    specs: list[QuotaWindowSpec] = []
    rpm, tpm = _pos_int(rpm_limit), _pos_int(tpm_limit)
    rpd, tpd = _pos_int(daily_request_limit), _pos_int(daily_token_limit)
    if rpm is not None or tpm is not None:
        specs.append(QuotaWindowSpec(_SECONDS_PER_MINUTE, rpm, tpm))
    if rpd is not None or tpd is not None:
        specs.append(QuotaWindowSpec(_SECONDS_PER_DAY, rpd, tpd))
    return tuple(specs)


def merge_window_trackers(
    existing: dict[int, WindowUsageState],
    specs: Sequence[QuotaWindowSpec],
    now: float,
) -> dict[int, WindowUsageState]:
    """Merge declarative window specs into mutable window trackers without losing usage."""
    for spec in specs:
        cur = existing.get(spec.window_seconds)
        if cur is None:
            existing[spec.window_seconds] = WindowUsageState(
                window_seconds=spec.window_seconds,
                request_limit=spec.request_limit,
                token_limit=spec.token_limit,
                window_started=now,
            )
        else:
            cur.request_limit = _tighter(cur.request_limit, spec.request_limit)
            cur.token_limit = _tighter(cur.token_limit, spec.token_limit)
    return existing


def roll_window_trackers(trackers: Mapping[int, WindowUsageState], now: float) -> None:
    """Reset any tracked window whose duration has elapsed at ``now``."""
    for state in trackers.values():
        if state.window_started <= 0.0 or (now - state.window_started) >= state.window_seconds:
            state.window_started = now
            state.requests_used = 0
            state.tokens_used = 0


def note_window_request(trackers: Mapping[int, WindowUsageState], now: float) -> None:
    """Increment request usage across every active tracked window."""
    roll_window_trackers(trackers, now)
    for state in trackers.values():
        state.requests_used += 1


def note_window_tokens(trackers: Mapping[int, WindowUsageState], tokens: int, now: float) -> None:
    """Increment token usage across every active tracked window."""
    if tokens <= 0:
        return
    roll_window_trackers(trackers, now)
    for state in trackers.values():
        state.tokens_used += tokens


def windows_budget_delay(trackers: Mapping[int, WindowUsageState], now: float) -> float:
    """Return max reset wait in seconds across any active exhausted window."""
    delays: list[float] = []
    for state in trackers.values():
        if state.window_started <= 0.0:
            continue
        elapsed = now - state.window_started
        if elapsed >= state.window_seconds:
            continue
        if (state.request_limit and state.requests_used >= state.request_limit) or (
            state.token_limit and state.tokens_used >= state.token_limit
        ):
            delays.append(max(0.0, state.window_started + state.window_seconds - now))
    return max(delays) if delays else 0.0


def windows_headroom_trickle_seconds(
    trackers: Mapping[int, WindowUsageState],
    policy: AimdPolicy,
    now: float,
) -> float:
    """Compute headroom-triggered trickle interval when any tracked window runs low."""
    cap = max(0.0, float(policy.max_trickle_interval_seconds))
    if cap <= 0.0 or not trackers:
        return 0.0
    intervals: list[float] = []
    for state in trackers.values():
        limit = state.request_limit
        if not limit or limit <= 0:
            continue
        elapsed = now - state.window_started if state.window_started > 0.0 else 0.0
        if elapsed >= state.window_seconds:
            continue
        remaining = max(0, limit - state.requests_used)
        ratio = remaining / float(limit)
        if remaining > 0 and (
            ratio <= policy.low_headroom_ratio or remaining <= _LOW_REMAINING_ABSOLUTE
        ):
            rem_window = max(0.0, state.window_seconds - elapsed)
            intervals.append(min(cap, rem_window / float(remaining)))
    return round(max(intervals), 3) if intervals else 0.0


def sync_state_windows(  # noqa: PLR0913
    trackers: dict[int, WindowUsageState],
    now: float,
    *,
    rpm_limit: int | None = None,
    tpm_limit: int | None = None,
    daily_request_limit: int | None = None,
    quota_windows: Sequence[Any] | None = None,
) -> None:
    """Attach normalized multi-window specs onto a bucket or pool window map."""
    specs = normalize_quota_windows(
        quota_windows,
        rpm_limit=rpm_limit if quota_windows is None else None,
        tpm_limit=tpm_limit if quota_windows is None else None,
        daily_request_limit=daily_request_limit if quota_windows is None else None,
    )
    if quota_windows is not None and not specs:
        trackers.clear()
        return
    merge_window_trackers(trackers, specs, now)


__all__ = [
    "QuotaWindowSpec",
    "WindowUsageState",
    "deserialize_window_trackers",
    "expire_stale_headroom_fields",
    "is_persisted_headroom_fresh",
    "merge_window_trackers",
    "normalize_quota_windows",
    "note_window_request",
    "note_window_tokens",
    "resolve_headroom_reset_at",
    "roll_window_trackers",
    "serialize_window_trackers",
    "shortest_window_seconds",
    "sync_state_windows",
    "windows_budget_delay",
    "windows_headroom_trickle_seconds",
]
