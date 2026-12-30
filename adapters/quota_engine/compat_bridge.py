"""Compatibility bridge wiring UnifiedQuotaEngine into legacy quota, admission, and scoring."""

from __future__ import annotations

import argparse
import json
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.quota_engine.catalog import ProviderQuotasCatalog, load_provider_quotas_catalog
from adapters.quota_engine.clock_resets import (
    next_window_reset_utc,
    parse_iso_utc,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")


class _SharedEngineHolder:
    engine: UnifiedQuotaEngine | None = None
    catalog_cache: ProviderQuotasCatalog | None = None
    lock = threading.RLock()


def shared_quota_engine() -> UnifiedQuotaEngine:
    """Return the process-wide ``UnifiedQuotaEngine`` (isolated to memory under unittest)."""
    with _SharedEngineHolder.lock:
        if _SharedEngineHolder.engine is None:
            _SharedEngineHolder.engine = UnifiedQuotaEngine(
                catalog=cached_provider_quotas_catalog()
            )
        return _SharedEngineHolder.engine


def reset_shared_quota_engine(engine: UnifiedQuotaEngine | None = None) -> None:
    """Replace or reset the process-wide ``UnifiedQuotaEngine`` instance."""
    with _SharedEngineHolder.lock:
        if _SharedEngineHolder.engine is not None and _SharedEngineHolder.engine is not engine:
            _SharedEngineHolder.engine.store.close()
        _SharedEngineHolder.engine = engine


def cached_provider_quotas_catalog() -> ProviderQuotasCatalog:
    """Return the cached declarative ``ProviderQuotasCatalog`` loaded from disk."""
    with _SharedEngineHolder.lock:
        if _SharedEngineHolder.catalog_cache is None:
            _SharedEngineHolder.catalog_cache = load_provider_quotas_catalog()
        return _SharedEngineHolder.catalog_cache


def is_provider_per_model(
    provider: str | None,
    *,
    catalog: ProviderQuotasCatalog | None = None,
) -> bool:
    """Return True when ``provider`` is declared ``per_model`` or ``unlimited`` in catalog."""
    cat = catalog or cached_provider_quotas_catalog()
    spec = cat.get_provider(provider)
    return spec is not None and spec.limit_scope in {"per_model", "unlimited"}


def provider_has_account_wide_windows(
    provider: str | None,
    *,
    catalog: ProviderQuotasCatalog | None = None,
) -> bool:
    """Return True when ``provider`` enforces shared account-wide quota windows."""
    cat = catalog or cached_provider_quotas_catalog()
    spec = cat.get_provider(provider)
    if spec is None:
        return True
    return spec.limit_scope in {"account_wide", "hybrid"} and bool(spec.account_windows)


def engine_slot_cooldown_detail(  # noqa: PLR0913
    slot: Mapping[str, Any],
    *,
    upstream_model: str | None = None,
    engine: UnifiedQuotaEngine | None = None,
    stakes: str = "standard",
    now: datetime | float | int | None = None,
) -> tuple[float, str, str]:
    """Return ``(remaining_seconds, cooling_key, scope)`` from ``UnifiedQuotaEngine``."""
    active = engine or shared_quota_engine()
    decision = active.check_admission(slot, upstream_model=upstream_model, stakes=stakes, now=now)
    if decision.admitted:
        return 0.0, "", ""
    key = f"{decision.provider}:{decision.upstream_model}:{decision.blocking_window or 'quota'}"
    scope = "account" if decision.blocking_scope == "account" else "model"
    wait_s = max(0.0, float(decision.retry_after_seconds))
    if decision.tier_unavailable and wait_s <= 0.0:
        wait_s = 86400.0
    return wait_s, key, scope


def engine_slot_headroom_and_signal(  # noqa: PLR0913
    slot: Mapping[str, Any],
    *,
    upstream_model: str | None = None,
    engine: UnifiedQuotaEngine | None = None,
    stakes: str = "standard",
    now: datetime | float | int | None = None,
) -> tuple[float, float]:
    """Return ``(headroom_override_or_1, scarcity_utilization_multiplier)`` for scoring."""
    active = engine or shared_quota_engine()
    decision = active.check_admission(slot, upstream_model=upstream_model, stakes=stakes, now=now)
    if not decision.admitted:
        return 0.0, 0.0
    sig = active.scarcity_and_utilization_signal(
        slot, upstream_model=upstream_model, stakes=stakes, now=now
    )
    return float(sig.get("remaining_ratio", 1.0)), float(sig.get("effective_multiplier", 1.0))


def sync_exchange_to_engine(  # noqa: PLR0913
    slot: Mapping[str, Any] | str,
    *,
    upstream_model: str | None = None,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
    error_body: str | None = None,
    total_tokens: int = 0,
    succeeded: bool = True,
    engine: UnifiedQuotaEngine | None = None,
) -> dict[str, Any] | None:
    """Mirror a completed cloud HTTP exchange into ``UnifiedQuotaEngine``."""
    active = engine or shared_quota_engine()
    if isinstance(slot, Mapping):
        prov = canonical_provider_key(
            str(slot.get("provider") or ""),
            slot_id=str(slot.get("model_id") or "") or None,
            endpoint_url=str(slot.get("endpoint_url") or "") or None,
        )
        if prov == "local_gpu":
            return None
    return active.record_call_result(
        slot,
        upstream_model=upstream_model,
        status_code=status_code,
        headers=headers,
        error_body=error_body,
        total_tokens=total_tokens,
        succeeded=succeeded,
    )


def add_drain_parser(verbs: Any) -> None:
    """Register the ``drain`` verb on the unified CLI parser."""
    p = verbs.add_parser("drain", help="Plan or execute an offline / sleep window quota drain.")
    p.add_argument("--for", dest="for_duration", default=None, metavar="DURATION")
    p.add_argument("--until", dest="until_clock", default=None, metavar="HH:MM")
    p.add_argument("--until-reset", action="store_true")
    p.add_argument("--mode", choices=["calibrate", "work", "mixed"], default="mixed")
    p.add_argument("--wake-buffer-minutes", type=int, default=None, metavar="N")
    p.add_argument("--use-post-reset-budget", action="store_true")
    p.add_argument("--max-cost-usd", type=float, default=None, metavar="USD")
    p.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    p.add_argument("--no-prompt", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true", dest="json_output")


def handle_drain(args: argparse.Namespace) -> int:
    """Execute ``python -m adapters.cli drain`` with zero catalog mutation."""
    from adapters.quota_engine.drain_planner import run_drain_session  # noqa: PLC0415
    from adapters.quota_engine.report import format_drain_plan  # noqa: PLC0415

    loaded, _err = load_catalog_payload(DEFAULT_MODELS_CATALOG_PATH)
    models = loaded if isinstance(loaded, Mapping) else {"models": []}
    result = run_drain_session(
        shared_quota_engine(),
        models,
        mode=str(getattr(args, "mode", "mixed") or "mixed"),
        for_duration=getattr(args, "for_duration", None),
        until_clock=getattr(args, "until_clock", None),
        until_reset=bool(getattr(args, "until_reset", False)),
        wake_buffer_minutes=getattr(args, "wake_buffer_minutes", None),
        use_post_reset_budget=bool(getattr(args, "use_post_reset_budget", False)),
        max_cost_usd=getattr(args, "max_cost_usd", None),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    if getattr(args, "json_output", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(format_drain_plan(result))
    return 0


def _ramp_factor(hours: float | None, ramp_hours: float) -> float:
    return (
        0.0
        if (ramp_hours <= 0.0 or hours is None or hours >= ramp_hours)
        else max(0.0, min(1.0, (ramp_hours - hours) / ramp_hours))
    )


def compute_scarcity_signal(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    quota: Any,
    *,
    stakes: str,
    active_drain_session: Mapping[str, Any] | None,
    current: datetime,
) -> dict[str, Any]:
    """Compute scarcity protection and smooth late-window utilization ramp multiplier."""
    long_p = {"calendar_midnight_tz", "calendar_month_utc"}
    high_s = {"high_stakes", "interactive"}
    all_w = [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]
    longs = [(sc, w) for sc, w in all_w if w.reset_policy in long_p and w.limit]
    if not longs:
        return {
            "is_scarce": False,
            "hours_until_reset": None,
            "remaining_ratio": 1.0,
            "scarcity_penalty": 0.0,
            "late_window_boost": 0.0,
            "effective_multiplier": 1.0,
        }
    st, spec = min(longs, key=lambda p: p[1].limit or 10**9)
    row = engine._refresh_row(quota, st, spec, current)  # noqa: SLF001
    pol = engine.catalog.scarcity_policy
    limit = int(row.get("limit_value") or spec.limit or 1)
    rem = max(0.0, min(1.0, (limit - int(row.get("used_value") or 0)) / float(max(1, limit))))
    rst = parse_iso_utc(row.get("reset_at_utc")) or next_window_reset_utc(
        spec.reset_policy, now=current, tz_name=spec.timezone or quota.reset_timezone
    )
    hrs = max(0.0, (rst - current).total_seconds() / 3600.0) if rst else None
    is_scarce = limit <= pol.scarce_rpd_ceiling
    sess = active_drain_session or engine.store.get_active_drain_session()
    in_drain = isinstance(sess, Mapping) and str(sess.get("status") or "").lower() == "running"
    ramp = _ramp_factor(hrs, float(pol.utilization_ramp_hours_before_reset))
    boost = round(0.5 * ramp * rem, 4) if rem > 0 else 0.0
    pen = 0.0
    if is_scarce and not in_drain and stakes not in high_s:
        pen = round(0.35 * (1.0 - ramp), 4)
    return {
        "is_scarce": is_scarce,
        "hours_until_reset": round(hrs, 3) if hrs is not None else None,
        "remaining_ratio": round(rem, 4),
        "scarcity_penalty": pen,
        "late_window_boost": boost,
        "effective_multiplier": round(max(0.1, 1.0 - pen + boost), 4),
    }


def run_drain_wave_item(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    item: Mapping[str, Any],
    session: Mapping[str, Any],
    *,
    current: datetime,
    post_reset: bool,
    job_runner: Any,
    streaks: dict[str, int],
    max_err: int,
) -> tuple[str, float]:
    """Execute one planned drain wave item honoring reset guards, admission, and error caps."""
    key = f"{item['provider']}:{item['upstream_model']}"
    if streaks.get(key, 0) >= max_err:
        return "skip", 0.0
    rdt = parse_iso_utc(item.get("reset_at_utc"))
    if not post_reset and rdt is not None and current >= rdt:
        return "post_reset_skip", 0.0
    dec = engine.check_admission(
        item["provider"],
        item["upstream_model"],
        stakes="drain",
        active_drain_session=session,
        now=current,
    )
    if not dec.admitted or job_runner is None:
        return "skip", 0.0
    res = job_runner(item)
    ok = bool(res.get("succeeded", True))
    engine.record_call_result(
        item["provider"],
        item["upstream_model"],
        status_code=int(res.get("status_code") or (200 if ok else 503)),
        headers=res.get("headers"),
        error_body=str(res.get("error_body") or "") if not ok else None,
        total_tokens=int(res.get("total_tokens") or 0),
        succeeded=ok,
        now=current,
    )
    if ok:
        streaks[key] = 0
        return "done", float(res.get("cost_usd") or 0.0)
    streaks[key] = streaks.get(key, 0) + 1
    return ("halted" if streaks[key] >= max_err else "failed"), 0.0


def select_eligible_drain_models(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None, max_cost: float
) -> list[Mapping[str, Any]]:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    out: list[Mapping[str, Any]] = []
    for m in raw:
        if not isinstance(m, Mapping) or not str(m.get("model_id") or "").strip():
            continue
        if str(m.get("status") or "").strip().lower() == "paused":
            continue
        top_cost = max(
            float(m.get("cost_per_1m_input") or 0), float(m.get("cost_per_1m_output") or 0)
        )
        if max_cost > 0.0 or top_cost <= 0.0:
            out.append(m)
    return out


__all__ = [
    "add_drain_parser",
    "cached_provider_quotas_catalog",
    "compute_scarcity_signal",
    "engine_slot_cooldown_detail",
    "engine_slot_headroom_and_signal",
    "handle_drain",
    "is_provider_per_model",
    "provider_has_account_wide_windows",
    "reset_shared_quota_engine",
    "run_drain_wave_item",
    "select_eligible_drain_models",
    "shared_quota_engine",
    "sync_exchange_to_engine",
]
