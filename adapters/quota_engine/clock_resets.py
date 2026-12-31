"""DST-aware calendar reset math and provider reset header parsing."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# safety-invariant: Unix epoch vs relative duration boundary (1e9 s)
_UNIX_EPOCH_FLOOR = 1_000_000_000
_DECEMBER = 12
_DURATION_TOKEN_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(ms|h|m|s)", re.IGNORECASE)
_UNIT_SECONDS: dict[str, float] = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}

# Pure-stdlib US DST offsets used strictly as a Windows fallback when IANA tzdata is absent.
_US_DST_ZONES: dict[str, tuple[int, str, str]] = {
    "america/los_angeles": (-8, "PST", "PDT"),
    "america/denver": (-7, "MST", "MDT"),
    "america/chicago": (-6, "CST", "CDT"),
    "america/new_york": (-5, "EST", "EDT"),
}


def _nth_sunday(year: int, month: int, nth: int) -> date:
    first = date(year, month, 1)
    days_to_sunday = (6 - first.weekday()) % 7
    return first + timedelta(days=days_to_sunday + 7 * (nth - 1))


class _UsDstTimezone(tzinfo):
    """Exact US DST rule (2nd Sunday March 02:00 to 1st Sunday November 02:00)."""

    def __init__(self, std_hours: int, std_name: str, dst_name: str) -> None:
        self._std_offset = timedelta(hours=std_hours)
        self._dst_delta = timedelta(hours=1)
        self._std_name = std_name
        self._dst_name = dst_name

    def _dst_bounds_naive(self, year: int) -> tuple[datetime, datetime]:
        start = datetime.combine(_nth_sunday(year, 3, 2), time(2, 0))
        end = datetime.combine(_nth_sunday(year, 11, 1), time(2, 0))
        return start, end

    def dst(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(0)
        naive = dt.replace(tzinfo=None)
        start, end = self._dst_bounds_naive(naive.year)
        return self._dst_delta if start <= naive < end else timedelta(0)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return self._std_offset + self.dst(dt)

    def tzname(self, dt: datetime | None) -> str:
        return self._dst_name if self.dst(dt) else self._std_name

    def fromutc(self, dt: datetime) -> datetime:
        std_local = (dt + self._std_offset).replace(tzinfo=None)
        start, end_dst = self._dst_bounds_naive(std_local.year)
        end_std = end_dst - self._dst_delta
        if start <= std_local < end_std:
            return (dt + self._std_offset + self._dst_delta).replace(tzinfo=self)
        return std_local.replace(tzinfo=self)


def resolve_timezone(tz_name: str | None) -> tzinfo:
    """Resolve an IANA timezone name via ``ZoneInfo`` with pure-stdlib US DST fallback."""
    cleaned = str(tz_name or "UTC").strip() or "UTC"
    if cleaned.upper() in {"UTC", "ETC/UTC", "Z"}:
        return UTC
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        if spec := _US_DST_ZONES.get(cleaned.lower()):
            return _UsDstTimezone(*spec)
        return UTC


def utc_now(now: datetime | float | int | None = None) -> datetime:
    """Normalize ``now`` (None, epoch float/int, or datetime) into an aware UTC datetime."""
    if now is None or isinstance(now, bool):
        return datetime.now(UTC)
    if isinstance(now, int | float):
        return datetime.fromtimestamp(float(now), tz=UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def to_iso_utc(dt: datetime | None) -> str | None:
    """Format an aware UTC datetime into compact ISO-8601 ``YYYY-MM-DDTHH:MM:SSZ``."""
    if dt is None:
        return None
    normalized = utc_now(dt).replace(microsecond=0)
    return normalized.isoformat().replace("+00:00", "Z")


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return utc_now(parsed)


def next_window_reset_utc(
    reset_policy: str,
    *,
    now: datetime | float | int | None = None,
    window_seconds: int | None = None,
    tz_name: str = "UTC",
) -> datetime | None:
    """Compute the next UTC reset instant for a declarative quota window policy."""
    current = utc_now(now)
    policy = str(reset_policy or "").strip().lower()
    if policy == "unlimited":
        return None
    if policy == "rolling_seconds":
        seconds = max(1, int(window_seconds or 60))
        return current + timedelta(seconds=seconds)
    if policy == "calendar_midnight_tz":
        tz = resolve_timezone(tz_name)
        local_now = current.astimezone(tz)
        next_day = local_now.date() + timedelta(days=1)
        next_midnight = datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=tz)
        return next_midnight.astimezone(UTC)
    if policy == "calendar_month_utc":
        year = current.year + (1 if current.month == _DECEMBER else 0)
        month = 1 if current.month == _DECEMBER else current.month + 1
        return datetime(year, month, 1, 0, 0, 0, tzinfo=UTC)
    return current + timedelta(seconds=max(1, int(window_seconds or 60)))


def parse_duration_seconds(raw: str | int | float | None) -> float | None:
    """Parse duration text such as ``8h``, ``90m``, ``1m30s``, ``500ms``, or plain seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        return max(0.0, float(raw))
    text = str(raw).strip().lower()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    pos = 0
    total = 0.0
    matched = False
    for match in _DURATION_TOKEN_RE.finditer(text):
        if match.start() != pos:
            return None
        total += float(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]
        pos = match.end()
        matched = True
    return total if matched and pos == len(text) else None


def parse_provider_reset_header(
    raw: str | int | float | None, *, now: datetime | float | int | None = None
) -> datetime | None:
    """Convert duration strings, epoch timestamps, or RFC-7231 HTTP dates to UTC datetime."""
    if raw is None or isinstance(raw, bool):
        return None
    current = utc_now(now)
    duration = parse_duration_seconds(raw)
    if duration is not None:
        if duration >= _UNIX_EPOCH_FLOOR:
            return datetime.fromtimestamp(duration, tz=UTC)
        return current + timedelta(seconds=math.ceil(duration))
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = parsedate_to_datetime(raw.strip())
            return utc_now(parsed)
        except (TypeError, ValueError, IndexError, OverflowError):
            return parse_iso_utc(raw)
    return None


def local_system_timezone() -> tzinfo:
    """Return the active local wall-clock timezone."""
    return datetime.now().astimezone().tzinfo or UTC


def format_reset_countdown_local(
    reset_at_utc: datetime | None,
    *,
    now: datetime | float | int | None = None,
    local_tz: tzinfo | None = None,
) -> str:
    """Format reset countdown plus local clock label (for example ``2h15m (03:00 EST)``)."""
    if reset_at_utc is None:
        return "-"
    current = utc_now(now)
    target = utc_now(reset_at_utc)
    remaining_s = max(0, int((target - current).total_seconds()))
    hours, rem = divmod(remaining_s, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        span = f"{hours}h{minutes:02d}m"
    elif minutes > 0:
        span = f"{minutes}m{seconds:02d}s"
    else:
        span = f"{seconds}s"
    tz = local_tz or local_system_timezone()
    local_dt = target.astimezone(tz)
    tz_label = local_dt.tzname() or "local"
    return f"{span} ({local_dt.strftime('%H:%M')} {tz_label})"


_CLOCK_PARTS, _MAX_CLOCK_HOUR, _MAX_CLOCK_MIN = 2, 23, 59


def parse_until_local_clock(until_clock: str, current: datetime, tz: tzinfo) -> datetime:
    """Resolve a 24-hour local ``HH:MM`` string to UTC, rolling across midnight if elapsed."""
    parts = until_clock.strip().split(":")
    if len(parts) != _CLOCK_PARTS or not (parts[0].isdigit() and parts[1].isdigit()):
        raise ValueError(f"--until expects HH:MM (24-hour local clock), got {until_clock!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= _MAX_CLOCK_HOUR and 0 <= minute <= _MAX_CLOCK_MIN):
        raise ValueError(f"--until hour/minute out of range: {until_clock!r}")
    local_now = current.astimezone(tz)
    cand = datetime.combine(local_now.date(), time(hour, minute), tzinfo=tz)
    if cand <= local_now:
        next_day = local_now.date() + timedelta(days=1)
        cand = datetime.combine(next_day, time(hour, minute), tzinfo=tz)
    return cand.astimezone(current.tzinfo)


def _soonest_calendar_reset(catalog: Any, current: datetime) -> datetime:
    long_p = {"calendar_midnight_tz", "calendar_month_utc"}
    resets = [
        dt
        for p in catalog.list_providers()
        if p.limit_scope != "unlimited"
        for w in (*p.account_windows, *p.model_default_windows)
        if w.reset_policy in long_p
        and (
            dt := next_window_reset_utc(
                w.reset_policy, now=current, tz_name=w.timezone or p.reset_timezone
            )
        )
    ]
    if resets:
        return min(resets)
    return next_window_reset_utc("calendar_midnight_tz", now=current, tz_name="UTC") or (
        current + timedelta(hours=8)
    )


def parse_drain_window(  # noqa: PLR0913
    *,
    for_duration: str | None = None,
    until_clock: str | None = None,
    until_reset: bool = False,
    engine: Any,
    now: datetime | float | int | None = None,
    local_tz: tzinfo | None = None,
) -> tuple[datetime, datetime, str]:
    """Resolve ``(started_at_utc, ends_at_utc, spec_label)`` from drain window CLI flags."""
    current = engine.now(now)
    tz = local_tz or local_system_timezone()
    if for_duration:
        secs = parse_duration_seconds(for_duration)
        if secs is None or secs <= 0:
            raise ValueError(f"--for requires a positive duration (e.g. 8h, 90m): {for_duration!r}")
        return current, current + timedelta(seconds=secs), f"for:{for_duration}"
    if until_clock:
        return current, parse_until_local_clock(until_clock, current, tz), f"until:{until_clock}"
    del until_reset
    return current, _soonest_calendar_reset(engine.catalog, current), "until_reset"


_LONG_RESET_POLICIES: frozenset[str] = frozenset({"calendar_midnight_tz", "calendar_month_utc"})
_HIGH_STAKES: frozenset[str] = frozenset({"high_stakes", "interactive"})


def evaluate_window_block(  # noqa: PLR0913
    spec: Any,
    row: Mapping[str, Any],
    *,
    default_tz: str,
    stakes: str,
    estimated_tokens: int,
    reserve: float,
    current: datetime,
) -> tuple[str, datetime | None, float] | None:
    """Return ``(reason, until_utc, wait_seconds)`` when a window blocks admission, else None."""
    if (blk := parse_iso_utc(row.get("blocked_until_utc"))) is not None and blk > current:
        return "window_blocked", blk, (blk - current).total_seconds()
    lim = row.get("limit_value")
    limit = spec.limit if lim is None else int(lim)
    if limit is None:
        return None
    used = int(row.get("used_value") or 0)
    rst = parse_iso_utc(row.get("reset_at_utc")) or next_window_reset_utc(
        spec.reset_policy,
        now=current,
        window_seconds=spec.window_seconds,
        tz_name=spec.timezone or default_tz,
    )
    wait_s = max(0.0, (rst - current).total_seconds()) if rst else 0.0
    if spec.metric == "tokens" and (
        used >= limit or (estimated_tokens > 0 and used + estimated_tokens > limit)
    ):
        return "tpm_limit_exceeded", rst, wait_s
    if used >= limit:
        return "window_exhausted", rst, wait_s
    if (
        spec.reset_policy in _LONG_RESET_POLICIES
        and reserve > 0.0
        and stakes not in _HIGH_STAKES
        and limit > 1
        and used >= max(1, math.floor(limit * (1.0 - reserve)))
    ):
        return "interactive_reserve_protected", rst, wait_s
    return None


__all__ = [
    "evaluate_window_block",
    "format_reset_countdown_local",
    "local_system_timezone",
    "next_window_reset_utc",
    "parse_drain_window",
    "parse_duration_seconds",
    "parse_iso_utc",
    "parse_provider_reset_header",
    "parse_until_local_clock",
    "resolve_timezone",
    "to_iso_utc",
    "utc_now",
]
