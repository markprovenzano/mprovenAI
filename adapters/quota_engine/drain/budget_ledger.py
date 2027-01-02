"""Cross-reset lane transition and thread-safe session budget cap ledger for drain."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from adapters.quota_engine.catalog import EffectiveModelQuota
from adapters.quota_engine.clock_resets import next_window_reset_utc, parse_iso_utc, to_iso_utc
from adapters.quota_engine.drain.helpers import is_scarce_quota, pick_budget_window
from adapters.quota_engine.drain.pacing import (
    budget_scope_key_for_item,
    classify_standard_wave_pacing,
    load_bootstrap_sample_floor,
    rpm_only_pacing,
)
from adapters.quota_engine.drain.preflight import did_drain_result_consume_call
from adapters.quota_engine.engine import UnifiedQuotaEngine


def _refresh_all_quota_windows(
    engine: UnifiedQuotaEngine, quota: EffectiveModelQuota, current: datetime
) -> None:
    for w_sc, w_spec in (
        *[("account", w) for w in quota.account_windows],
        *[("model", w) for w in quota.model_windows],
    ):
        engine.refresh_window(quota, w_sc, w_spec, current)


def transition_item_after_reset(  # noqa: PLR0913
    engine: UnifiedQuotaEngine,
    item: Mapping[str, Any],
    *,
    current: datetime,
    eff_stop: datetime | None,
    mode: str,
    min_samples: int,
    ignore_proportional_pacing: bool,
) -> dict[str, Any] | None:
    """Refresh a lane crossing ``reset_at_utc`` and compute its post-reset budget cap."""
    quota = engine.catalog.resolve(str(item["provider"]), str(item["upstream_model"]))
    if engine.is_tier_unavailable(quota):
        return None
    _refresh_all_quota_windows(engine, quota, current)
    picked = pick_budget_window(quota)
    if picked is None:
        return {**item, "reset_at_utc": None, **rpm_only_pacing()}
    sc, spec, is_long = picked
    row = engine.refresh_window(quota, sc, spec, current)
    if row.get("tier_unavailable"):
        return None
    raw_lim = row.get("limit_value")
    lim = int(raw_lim if raw_lim is not None else (spec.limit if spec.limit is not None else 0))
    rem = max(0, lim - int(row.get("used_value") or 0))
    new_reset = (
        next_window_reset_utc(
            spec.reset_policy,
            now=current,
            window_seconds=spec.window_seconds,
            tz_name=spec.timezone or quota.reset_timezone,
        )
        if is_long
        else None
    )
    new_reset_iso = to_iso_utc(new_reset)
    if new_reset is not None and eff_stop is not None and new_reset < eff_stop:
        return {
            **item,
            "remaining_requests": rem,
            "limit_requests": lim,
            "reset_at_utc": new_reset_iso,
            "pacing_layer": "expiring_first",
            "session_budget_cap": None,
            "budget_scope_key": None,
        }
    is_scarce = is_scarce_quota(
        quota, engine.catalog.scarcity_policy.scarce_rpd_ceiling, current=current, engine=engine
    )
    pacing = classify_standard_wave_pacing(
        quota=quota,
        scope_type=sc,
        spec=spec,
        is_long=is_long,
        reset_dt=new_reset,
        eff_stop=eff_stop or current,
        remaining=rem,
        limit=lim,
        is_scarce_rpd=is_scarce,
        mode=mode,
        sample_count=max(0, int(item.get("sample_count") or 0)),
        min_samples=min_samples,
        ignore_proportional_pacing=ignore_proportional_pacing,
        is_discovered_candidate=bool(item.get("is_discovered_candidate")),
    )
    if pacing is None:
        layer = "scarce_protected" if is_scarce else "reset_proportional"
        bkey = budget_scope_key_for_item(
            quota.provider_id, quota.upstream_model, scope_type=sc, pacing_layer=layer
        )
        return {
            **item,
            "remaining_requests": rem,
            "limit_requests": lim,
            "reset_at_utc": new_reset_iso,
            "pacing_layer": layer,
            "session_budget_cap": 0,
            "budget_scope_key": bkey,
            "target_end_fraction": None,
        }
    return {
        **item,
        "remaining_requests": rem,
        "limit_requests": lim,
        "reset_at_utc": new_reset_iso,
        **pacing,
    }


@dataclass
class SessionBudgetLedger:
    """Thread-safe session budget cap tracker and cross-reset transition coordinator."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    used: dict[str, int] = field(default_factory=dict)
    inflight: dict[str, int] = field(default_factory=dict)
    gen: dict[str, str] = field(default_factory=dict)
    caps: dict[str, int | None] = field(default_factory=dict)

    def is_open(self, item: Mapping[str, Any]) -> bool:
        """Return True while ``item`` stays within its active session budget cap."""
        cap, bkey = item.get("session_budget_cap"), item.get("budget_scope_key")
        if not bkey:
            return cap is None or int(cap) > 0
        key = str(bkey)
        with self.lock:
            eff_cap = self.caps.get(key, cap)
            if eff_cap is None:
                return True
            return (self.used.get(key, 0) + self.inflight.get(key, 0)) < int(eff_cap)

    def reserve(self, item: Mapping[str, Any]) -> None:
        """Reserve one in-flight call against ``item``'s budget key on dispatch."""
        if bkey := item.get("budget_scope_key"):
            key = str(bkey)
            with self.lock:
                self.inflight[key] = self.inflight.get(key, 0) + 1

    def settle(self, item: Mapping[str, Any], out: str, res: Mapping[str, Any]) -> None:
        """Settle a completed in-flight call into consumed session budget."""
        if bkey := item.get("budget_scope_key"):
            key, trials = str(bkey), max(0, int(res.get("trials_recorded") or 0))
            with self.lock:
                self.inflight[key] = max(0, self.inflight.get(key, 0) - 1)
                if did_drain_result_consume_call(out, res):
                    self.used[key] = self.used.get(key, 0) + max(1, trials)

    def transition_if_reset(
        self,
        ctx: Any,
        group: list[Mapping[str, Any]],
        idx: int,
        item: Mapping[str, Any],
        cur: datetime,
    ) -> Mapping[str, Any] | None:
        """Refresh a lane crossing ``reset_at_utc`` and bind its post-reset budget cap."""
        rdt = parse_iso_utc(item.get("reset_at_utc"))
        if rdt is None or cur < rdt or not ctx.post_reset:
            return item
        updated = transition_item_after_reset(
            ctx.engine,
            item,
            current=cur,
            eff_stop=ctx.eff_stop,
            mode=ctx.mode,
            min_samples=ctx.advisory_sample_target or load_bootstrap_sample_floor(),
            ignore_proportional_pacing=ctx.ignore_proportional_pacing,
        )
        if updated is None:
            return None
        group[idx] = updated
        if bkey := updated.get("budget_scope_key"):
            key, g = str(bkey), str(updated.get("reset_at_utc") or "")
            with self.lock:
                if self.gen.get(key) != g:
                    self.gen[key], self.used[key] = g, 0
                    self.caps[key] = updated.get("session_budget_cap")
        return updated


__all__ = ["SessionBudgetLedger", "transition_item_after_reset"]
