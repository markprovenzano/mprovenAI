"""Activation bootstrap and reset-proportional pacing helpers for offline drain."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.onboarding_parts import model_onboard_warehouse as mow
from adapters.onboarding_parts.model_onboard_exclusions import aggregate_dossier_rows
from adapters.quota_engine.catalog import (
    EffectiveModelQuota,
    QuotaWindowSpec,
    normalize_upstream_model_key,
)
from adapters.quota_engine.clock_resets import resolve_timezone, utc_now

_BOOTSTRAP_MODES: frozenset[str] = frozenset({"calibrate", "mixed"})
_LONG_POLICIES: frozenset[str] = frozenset(
    {"calendar_midnight_tz", "calendar_month_utc", "rolling_24h"}
)


def pick_budget_window(quota: Any) -> tuple[str, Any, bool] | None:
    """Pick the governing long (or tightest short) quota window for drain budgeting."""
    windows = [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]
    longs = [
        (sc, w) for sc, w in windows if w.reset_policy in _LONG_POLICIES and w.limit is not None
    ]
    pool = longs or [(sc, w) for sc, w in windows if w.limit is not None]
    if not pool:
        return None
    sc, spec = min(pool, key=lambda p: p[1].limit if p[1].limit is not None else 10**9)
    return sc, spec, bool(longs)


def load_bootstrap_sample_floor(workspace_root: Path | str | None = None) -> int:
    """Load ``min_samples_for_advisory`` declaratively from ``catalogs/eval_benchmarks/``."""
    root = Path(workspace_root) if workspace_root is not None else Path(".")
    min_samples, _min_pass = mow.resolve_warehouse_graduation_floors(root)
    return max(1, int(min_samples))


def load_warehouse_sample_counts(
    workspace_root: Path | str | None = None,
    *,
    analytics_db_path: Path | str | None = None,
) -> dict[tuple[str, str], int]:
    """Read per-model verified capability sample counts read-only (failing safe to empty)."""
    db_path = mow.resolve_onboard_warehouse_path(
        Path(workspace_root) if workspace_root is not None else Path("."), analytics_db_path
    )
    if db_path is None:
        return {}
    counts: dict[tuple[str, str], int] = {}
    for item in aggregate_dossier_rows(mow.read_warehouse_dossier_rows(db_path)):
        prov = str(item.get("provider") or "").strip().lower()
        ukey = normalize_upstream_model_key(str(item.get("upstream_model") or ""))
        if prov and ukey:
            counts[(prov, ukey)] = counts.get((prov, ukey), 0) + max(
                0, int(item.get("sample_count") or 0)
            )
    return counts


def lookup_model_sample_count(
    sample_counts: Mapping[tuple[str, str], int],
    provider: str,
    upstream_model: str,
    *,
    raw_upstream_model: str | None = None,
) -> int:
    """Return verified warehouse capability sample count for a model (defaulting to 0)."""
    prov = str(provider or "").strip().lower()
    keys = {normalize_upstream_model_key(upstream_model)}
    if raw_upstream_model:
        keys.add(normalize_upstream_model_key(raw_upstream_model))
    return max((int(sample_counts.get((prov, k), 0)) for k in keys if k), default=0)


def window_duration_seconds_for_reset(
    reset_policy: str,
    *,
    reset_at_utc: datetime | None,
    window_seconds: int | None = None,
    tz_name: str = "UTC",
) -> float | None:
    """Compute exact window duration in seconds dynamically from calendar or rolling policy."""
    if reset_at_utc is None:
        return None
    policy, day_s = str(reset_policy or "").strip().lower(), 86400.0
    if policy == "calendar_month_utc":
        end_utc = utc_now(reset_at_utc)
        py, pm = (end_utc.year - 1, 12) if end_utc.month == 1 else (end_utc.year, end_utc.month - 1)
        return max(day_s, (end_utc - datetime(py, pm, 1, tzinfo=UTC)).total_seconds())
    if policy == "calendar_midnight_tz":
        tz = resolve_timezone(tz_name)
        end_l = utc_now(reset_at_utc).astimezone(tz)
        pd = end_l.date() - timedelta(days=1)
        dur = (
            end_l.astimezone(UTC) - datetime(pd.year, pd.month, pd.day, tzinfo=tz).astimezone(UTC)
        ).total_seconds()
        return dur if dur > 0.0 else day_s
    if policy == "rolling_24h":
        return day_s
    if (
        policy == "rolling_seconds"
        and window_seconds is not None
        and float(window_seconds) >= day_s
    ):
        return float(window_seconds)
    return None


def compute_proportional_budget(
    *,
    limit_value: int,
    used_value: int,
    reset_at_utc: datetime,
    eff_stop_utc: datetime,
    window_duration_seconds: float,
) -> tuple[float, int]:
    """Compute ``(target_end_fraction, proportional_budget)`` at ``eff_stop_utc``."""
    if limit_value <= 0 or window_duration_seconds <= 0.0:
        return 0.0, 0
    secs_until_reset = max(0.0, (utc_now(reset_at_utc) - utc_now(eff_stop_utc)).total_seconds())
    raw_frac = (window_duration_seconds - secs_until_reset) / window_duration_seconds
    frac = min(1.0, max(0.0, raw_frac))
    target_allowed = math.floor(limit_value * frac)
    used = max(0, int(used_value))
    rem = max(0, int(limit_value) - used)
    return frac, min(rem, max(0, target_allowed - used))


def budget_scope_key_for_item(
    provider: str, upstream_model: str, *, scope_type: str | None, pacing_layer: str
) -> str:
    """Resolve the session budget tracking key for a paced cloud drain item."""
    if pacing_layer == "activation_bootstrap":
        return f"model:{provider}:{upstream_model}"
    if scope_type == "account":
        return f"account:{provider}"
    return f"model:{provider}:{upstream_model}"


def _pacing_meta(  # noqa: PLR0913
    layer: str,
    *,
    cap: int | None = None,
    bkey: str | None = None,
    frac: float | None = None,
    spec: QuotaWindowSpec | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    return {
        "pacing_layer": layer,
        "session_budget_cap": cap,
        "budget_scope_key": bkey,
        "target_end_fraction": round(frac, 6) if frac is not None else None,
        "window_metric": spec.metric if spec is not None else "requests",
        "window_name": spec.window_name if spec is not None else None,
        "window_scope": scope,
    }


def rpm_only_pacing(
    spec: QuotaWindowSpec | None = None, scope_type: str | None = None
) -> dict[str, Any]:
    """Return pacing metadata for pure-RPM or unlimited lanes."""
    return _pacing_meta("rpm_only", spec=spec, scope=scope_type)


def _bootstrap_pacing(
    q: EffectiveModelQuota,
    cap: int,
    frac: float | None = None,
    *,
    spec: QuotaWindowSpec | None = None,
    sc: str | None = None,
) -> dict[str, Any]:
    bkey = budget_scope_key_for_item(
        q.provider_id, q.upstream_model, scope_type="model", pacing_layer="activation_bootstrap"
    )
    return _pacing_meta("activation_bootstrap", cap=cap, bkey=bkey, frac=frac, spec=spec, scope=sc)


def _classify_proportional_or_monthly(  # noqa: PLR0913
    *,
    quota: EffectiveModelQuota,
    scope_type: str | None,
    spec: QuotaWindowSpec | None = None,
    reset_dt: datetime,
    eff_stop: datetime,
    dur: float,
    remaining: int,
    limit: int,
    is_monthly: bool,
    allow_boot: bool,
    boot_cap: int,
    ignore_proportional_pacing: bool,
    waking_post_reset: bool,
) -> dict[str, Any] | None:
    if limit <= 0 or (remaining <= 0 and not waking_post_reset):
        return None
    if ignore_proportional_pacing:
        return _pacing_meta("uncapped_override", spec=spec, scope=scope_type)
    used = max(0, limit - max(0, remaining))
    frac, prop_budget = compute_proportional_budget(
        limit_value=limit,
        used_value=used,
        reset_at_utc=reset_dt,
        eff_stop_utc=eff_stop,
        window_duration_seconds=dur,
    )
    monthly_boot = is_monthly and allow_boot and used == 0 and boot_cap > 0
    if prop_budget > 0:
        if monthly_boot and prop_budget < boot_cap:
            return _bootstrap_pacing(quota, boot_cap, frac=frac, spec=spec, sc=scope_type)
        bkey = budget_scope_key_for_item(
            quota.provider_id,
            quota.upstream_model,
            scope_type=scope_type,
            pacing_layer="reset_proportional",
        )
        return _pacing_meta(
            "reset_proportional", cap=prop_budget, bkey=bkey, frac=frac, spec=spec, scope=scope_type
        )
    return (
        _bootstrap_pacing(quota, boot_cap, frac=frac, spec=spec, sc=scope_type)
        if monthly_boot
        else None
    )


def classify_standard_wave_pacing(  # noqa: PLR0913
    *,
    quota: EffectiveModelQuota,
    scope_type: str | None,
    spec: QuotaWindowSpec | None,
    is_long: bool,
    reset_dt: datetime | None,
    eff_stop: datetime,
    remaining: int,
    limit: int,
    is_scarce_rpd: bool,
    mode: str,
    sample_count: int,
    min_samples: int,
    ignore_proportional_pacing: bool = False,
    is_discovered_candidate: bool = False,
    waking_post_reset: bool = False,
) -> dict[str, Any] | None:
    """Classify Layer 1 activation bootstrap or Layer 2 reset-proportional pacing for Wave 2."""
    if not is_long or spec is None or reset_dt is None:
        return rpm_only_pacing(spec, scope_type)
    dur = window_duration_seconds_for_reset(
        spec.reset_policy,
        reset_at_utc=reset_dt,
        window_seconds=spec.window_seconds,
        tz_name=spec.timezone or quota.reset_timezone,
    )
    if dur is None:
        return rpm_only_pacing(spec, scope_type)
    is_monthly = spec.reset_policy == "calendar_month_utc"
    allow_boot = (
        not is_discovered_candidate
        and str(mode or "").strip().lower() in _BOOTSTRAP_MODES
        and sample_count < min_samples
    )
    boot_need = max(0, min_samples - sample_count)
    boot_cap = boot_need if waking_post_reset else min(max(0, remaining), boot_need)
    if is_scarce_rpd and not is_monthly:
        return (
            _bootstrap_pacing(quota, boot_cap, spec=spec, sc=scope_type)
            if allow_boot and boot_cap > 0
            else None
        )
    return _classify_proportional_or_monthly(
        quota=quota,
        scope_type=scope_type,
        spec=spec,
        reset_dt=reset_dt,
        eff_stop=eff_stop,
        dur=dur,
        remaining=remaining,
        limit=limit,
        is_monthly=is_monthly,
        allow_boot=allow_boot,
        boot_cap=boot_cap,
        ignore_proportional_pacing=ignore_proportional_pacing,
        waking_post_reset=waking_post_reset,
    )


def plan_cloud_lane_bucket(  # noqa: PLR0913
    quota: EffectiveModelQuota,
    *,
    reset_dt: datetime | None,
    eff_stop: datetime,
    remaining: int,
    limit: int,
    is_scarce_rpd: bool,
    mode: str,
    sample_count: int,
    min_samples: int,
    ignore_proportional_pacing: bool,
    is_discovered_candidate: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    """Assign a cloud lane to Wave 1 (expiring) or Wave 2 with its pacing metadata."""
    picked = pick_budget_window(quota)
    sc, spec, is_long = picked if picked is not None else (None, None, False)
    if reset_dt is not None and reset_dt < eff_stop:
        return "expiring", _pacing_meta("expiring_first", spec=spec, scope=sc)
    pacing = classify_standard_wave_pacing(
        quota=quota,
        scope_type=sc,
        spec=spec,
        is_long=is_long,
        reset_dt=reset_dt,
        eff_stop=eff_stop,
        remaining=remaining,
        limit=limit,
        is_scarce_rpd=is_scarce_rpd,
        mode=mode,
        sample_count=sample_count,
        min_samples=min_samples,
        ignore_proportional_pacing=ignore_proportional_pacing,
        is_discovered_candidate=is_discovered_candidate,
    )
    return ("standard", pacing) if pacing is not None else None


__all__ = [
    "_LONG_POLICIES",
    "budget_scope_key_for_item",
    "classify_standard_wave_pacing",
    "compute_proportional_budget",
    "load_bootstrap_sample_floor",
    "load_warehouse_sample_counts",
    "lookup_model_sample_count",
    "pick_budget_window",
    "plan_cloud_lane_bucket",
    "rpm_only_pacing",
    "window_duration_seconds_for_reset",
]
