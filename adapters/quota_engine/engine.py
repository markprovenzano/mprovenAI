"""Unified SQLite quota engine with calendar resets, scarcity reserve, and multi-model isolation."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.quota_engine.catalog import (
    EffectiveModelQuota,
    ProviderQuotasCatalog,
    QuotaWindowSpec,
    load_provider_quotas_catalog,
)
from adapters.quota_engine.classifier import apply_mapped_headers, persist_classified_fault
from adapters.quota_engine.classifier_rules import (
    compute_clamped_max_tokens,
    window_usage_delta,
)
from adapters.quota_engine.clock_resets import (
    evaluate_window_block,
    next_window_reset_utc,
    parse_iso_utc,
    to_iso_utc,
    utc_now,
)
from adapters.quota_engine.probes import (
    is_drain_session_active as _drain_active,
)
from adapters.quota_engine.probes import (
    resolve_slot_provider_and_model as _slot_identity,
)
from adapters.quota_engine.sqlite_store import RuntimeStateStore, blank_window_row

_LONG_POLICIES: frozenset[str] = frozenset({"calendar_midnight_tz", "calendar_month_utc"})
_FAULT_CODES: frozenset[int] = frozenset({402, 429})


@dataclass(frozen=True)
class QuotaAdmissionResult:
    """Decision emitted by ``UnifiedQuotaEngine.check_admission``."""

    admitted: bool
    reason: str
    provider: str
    upstream_model: str
    blocking_window: str | None = None
    blocking_scope: str | None = None
    blocked_until_utc: str | None = None
    retry_after_seconds: float = 0.0
    reserve_ratio_applied: float = 0.0
    tier_unavailable: bool = False


def _skey(quota: EffectiveModelQuota, scope_type: str) -> str:
    return quota.provider_id if scope_type == "account" else quota.upstream_model


def _all_windows(quota: EffectiveModelQuota) -> list[tuple[str, QuotaWindowSpec]]:
    return [("account", w) for w in quota.account_windows] + [
        ("model", w) for w in quota.model_windows
    ]


def _reject(  # noqa: PLR0913
    quota: EffectiveModelQuota,
    reason: str,
    *,
    wname: str,
    scope: str,
    until: datetime | None = None,
    wait_s: float = 0.0,
    reserve: float = 0.0,
    tier_unavailable: bool = False,
) -> QuotaAdmissionResult:
    return QuotaAdmissionResult(
        False,
        reason,
        quota.provider_id,
        quota.upstream_model,
        wname,
        scope,
        to_iso_utc(until),
        round(max(0.0, wait_s), 3),
        reserve,
        tier_unavailable,
    )


class UnifiedQuotaEngine:
    """Declarative SQLite quota engine governing multi-window admission and scarcity signals."""

    def __init__(
        self,
        *,
        catalog: ProviderQuotasCatalog | None = None,
        catalog_path: Path | None = None,
        store: RuntimeStateStore | None = None,
        db_path: Path | str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.catalog = catalog or load_provider_quotas_catalog(catalog_path)
        self.store = store or RuntimeStateStore(db_path=db_path)
        self._clock = clock or (lambda: utc_now(None))

    def now(self, override: datetime | float | int | None = None) -> datetime:
        """Return current aware UTC datetime."""
        return utc_now(override) if override is not None else utc_now(self._clock())

    def refresh_window(
        self, quota: EffectiveModelQuota, scope_type: str, spec: QuotaWindowSpec, current: datetime
    ) -> dict[str, Any]:
        """Refresh an expired persisted window row in SQLite and return the live state."""
        now_iso, skey = to_iso_utc(current) or "", _skey(quota, scope_type)
        row = self.store.get_window(quota.provider_id, scope_type, skey, spec.window_name)
        if row is None:
            return blank_window_row(
                quota.provider_id,
                scope_type,
                skey,
                spec.window_name,
                metric=spec.metric,
                limit=spec.limit,
                now_iso=now_iso,
            )
        changed = False
        if (rst := parse_iso_utc(row.get("reset_at_utc"))) is not None and current >= rst:
            row["used_value"], row["reset_at_utc"], changed = 0, None, True
        if (blk := parse_iso_utc(row.get("blocked_until_utc"))) is not None and current >= blk:
            row["blocked_until_utc"], changed = None, True
        if changed:
            row["updated_at_utc"] = now_iso
            self.store.upsert_window(row)
        return row

    def resolve_outbound_max_tokens(
        self,
        slot: Mapping[str, Any] | str,
        requested_max_tokens: int,
        *,
        upstream_model: str | None = None,
        estimated_input_tokens: int = 0,
        now: datetime | float | int | None = None,
    ) -> int:
        """Clamp outbound ``max_tokens`` dynamically within SQLite learned and catalog ceilings."""
        current = self.now(now)
        quota = self.catalog.resolve(*_slot_identity(slot, upstream_model))
        return compute_clamped_max_tokens(
            self,
            quota,
            requested_max_tokens,
            estimated_input_tokens=estimated_input_tokens,
            current=current,
        )

    def _is_tier_unavailable(self, quota: EffectiveModelQuota) -> bool:
        if not quota.free_tier_supported:
            return True
        return any(
            bool(r.get("tier_unavailable"))
            for st in ("account", "model")
            for r in self.store.list_windows(
                provider=quota.provider_id, scope_type=st, scope_key=_skey(quota, st)
            )
        )

    def is_tier_unavailable(self, quota: EffectiveModelQuota) -> bool:
        """Return True when ``quota`` is parked in the billing-gated ``tier_unavailable`` pen."""
        return self._is_tier_unavailable(quota)

    def clear_provider_tier_unavailable(self, provider: str) -> dict[str, Any]:
        """Clear persisted ``tier_access`` / ``tier_unavailable`` flags for ``provider`` only."""
        from adapters.model_check_parts.model_lineage import canonical_provider_key  # noqa: PLC0415

        raw = str(provider or "").strip().lower()
        canon = canonical_provider_key(raw) or raw
        targets = tuple(dict.fromkeys(p for p in (canon, raw) if p))
        cleared = sum(self.store.clear_provider_tier_unavailable(p) for p in targets)
        return {"provider": canon, "cleared_rows": cleared, "catalogs_mutated": False}

    def _is_scarce_rpd(self, quota: EffectiveModelQuota, current: datetime) -> bool:
        ceil = self.catalog.scarcity_policy.scarce_rpd_ceiling
        for sc, w in _all_windows(quota):
            if w.reset_policy not in _LONG_POLICIES or w.metric != "requests":
                continue
            raw_lim = self.refresh_window(quota, sc, w, current).get("limit_value")
            lim = raw_lim if isinstance(raw_lim, int) and not isinstance(raw_lim, bool) else w.limit
            if lim is not None and lim <= ceil:
                return True
        return False

    def check_admission(  # noqa: PLR0913
        self,
        slot: Mapping[str, Any] | str,
        upstream_model: str | None = None,
        *,
        stakes: str = "standard",
        is_probe: bool = False,
        estimated_tokens: int = 0,
        active_drain_session: Mapping[str, Any] | None = None,
        now: datetime | float | int | None = None,
    ) -> QuotaAdmissionResult:
        """Evaluate pre-dispatch quota admission across applicable account and model windows."""
        current = self.now(now)
        quota = self.catalog.resolve(*_slot_identity(slot, upstream_model))
        if self.is_tier_unavailable(quota):
            return _reject(
                quota, "tier_unavailable", wname="tier_access", scope="model", tier_unavailable=True
            )
        if is_probe and self._is_scarce_rpd(quota, current):
            return _reject(quota, "scarce_rpd_probe_blocked", wname="rpd", scope="model")
        sess = (
            active_drain_session
            if active_drain_session is not None
            else self.store.get_active_drain_session()
        )
        reserve = (
            0.0
            if _drain_active(sess, current)
            else self.catalog.scarcity_policy.interactive_reserve_ratio
        )
        for scope_type, spec in _all_windows(quota):
            row = self.refresh_window(quota, scope_type, spec, current)
            hit = evaluate_window_block(
                spec,
                row,
                default_tz=quota.reset_timezone,
                stakes=stakes,
                estimated_tokens=estimated_tokens,
                reserve=reserve,
                current=current,
            )
            if hit is not None:
                return _reject(
                    quota,
                    hit[0],
                    wname=spec.window_name,
                    scope=scope_type,
                    until=hit[1],
                    wait_s=hit[2],
                    reserve=reserve,
                )
        return QuotaAdmissionResult(
            True, "admitted", quota.provider_id, quota.upstream_model, reserve_ratio_applied=reserve
        )

    def record_call_start(  # noqa: PLR0913
        self,
        slot: Mapping[str, Any] | str,
        upstream_model: str | None = None,
        *,
        job_id: str = "",
        ttl_seconds: int = 120,
        now: datetime | float | int | None = None,
    ) -> str:
        """Record an in-flight lease in SQLite and return its ``lease_id``."""
        current = self.now(now)
        quota = self.catalog.resolve(*_slot_identity(slot, upstream_model))
        st = "account" if quota.limit_scope == "account_wide" else "model"
        now_iso = to_iso_utc(current) or ""
        self.store.purge_expired_leases(now_iso)
        lid = f"lease_{uuid.uuid4().hex[:12]}"
        exp_iso = to_iso_utc(current + timedelta(seconds=max(1, int(ttl_seconds)))) or ""
        self.store.acquire_lease(
            lease_id=lid,
            provider=quota.provider_id,
            scope_type=st,
            scope_key=_skey(quota, st),
            job_id=job_id or lid,
            acquired_at_utc=now_iso,
            expires_at_utc=exp_iso,
        )
        return lid

    def _increment_windows(
        self,
        quota: EffectiveModelQuota,
        *,
        count_req: bool,
        tokens: int,
        completion_tokens: int = 0,
        current: datetime,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        now_iso = to_iso_utc(current) or ""
        rows: dict[tuple[str, str], dict[str, Any]] = {}
        for st, spec in _all_windows(quota):
            row = self.refresh_window(quota, st, spec, current)
            delta = window_usage_delta(
                spec,
                count_req=count_req,
                tokens=tokens,
                completion_tokens=completion_tokens,
                last_429_reason=row.get("last_429_reason"),
            )
            if delta > 0:
                row["used_value"] = int(row.get("used_value") or 0) + delta
                if not row.get("reset_at_utc"):
                    dt = next_window_reset_utc(
                        spec.reset_policy,
                        now=current,
                        window_seconds=spec.window_seconds,
                        tz_name=spec.timezone or quota.reset_timezone,
                    )
                    row["reset_at_utc"] = to_iso_utc(dt)
                row["updated_at_utc"] = now_iso
                self.store.upsert_window(row)
            rows[(st, spec.window_name)] = row
        return rows

    def record_call_result(  # noqa: PLR0913
        self,
        slot: Mapping[str, Any] | str,
        upstream_model: str | None = None,
        *,
        lease_id: str | None = None,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        error_body: str | None = None,
        total_tokens: int = 0,
        completion_tokens: int = 0,
        succeeded: bool = True,
        now: datetime | float | int | None = None,
    ) -> dict[str, Any]:
        """Release lease, increment usage, apply live headers, and classify 429/402 faults."""
        if lease_id:
            self.store.release_lease(lease_id)
        current = self.now(now)
        quota = self.catalog.resolve(*_slot_identity(slot, upstream_model))
        count_req = bool(succeeded) or quota.count_failed_requests_against_quota
        rows = self._increment_windows(
            quota,
            count_req=count_req,
            tokens=max(0, int(total_tokens)),
            completion_tokens=max(0, int(completion_tokens)),
            current=current,
        )
        apply_mapped_headers(self.store, quota, headers, rows, current)
        cls = None
        if status_code in _FAULT_CODES:
            cls = persist_classified_fault(
                self.store,
                quota,
                rows,
                status_code=status_code,
                error_body=error_body,
                headers=headers,
                scarcity_policy=self.catalog.scarcity_policy,
                current=current,
            )
        return {
            "provider": quota.provider_id,
            "upstream_model": quota.upstream_model,
            "classification": cls,
        }

    def scarcity_and_utilization_signal(  # noqa: PLR0913
        self,
        slot: Mapping[str, Any] | str,
        upstream_model: str | None = None,
        *,
        stakes: str = "standard",
        active_drain_session: Mapping[str, Any] | None = None,
        now: datetime | float | int | None = None,
    ) -> dict[str, Any]:
        """Compute scarcity protection and smooth late-window utilization ramp multiplier."""
        from adapters.quota_engine.compat_bridge import compute_scarcity_signal  # noqa: PLC0415

        current = self.now(now)
        quota = self.catalog.resolve(*_slot_identity(slot, upstream_model))
        return compute_scarcity_signal(
            self, quota, stakes=stakes, active_drain_session=active_drain_session, current=current
        )


__all__ = ["QuotaAdmissionResult", "UnifiedQuotaEngine"]
