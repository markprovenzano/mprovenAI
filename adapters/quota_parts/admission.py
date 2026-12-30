"""Unified read-before-dispatch telemetry admission gate and three-scope fault isolation."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from adapters.quota_parts.admission_policy import (
    AdmissionPolicy,
    classify_fault_scope,
    load_admission_policy,
    resolve_outcome_fault_scope,
)
from adapters.quota_parts.admission_state import (
    apply_governor_timeout_backoff,
    reprobe_keys_for_identity,
)
from adapters.quota_parts.admission_types import (
    AdmissionDecision,
    LeaseBook,
    VariantQuarantine,
    VariantQuarantineBook,
    check_reprobe_gate,
    inspect_cloud_admission,
    is_tag_loaded_in_vram,
    probe_vram_tags,
    slot_identity,
)
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.headers import DAILY_QUOTA_CAP_SCOPE
from adapters.quota_parts.rolling_window import RollingOutcomeWindow
from mprovenAI.harness.runtime_policy import redact_payload_values

VramProbeFn = Callable[[str | None], set[str] | None]


class TelemetryAdmissionController:
    """Unified pre-dispatch gate combining VRAM residency, quota headers, leases, and outcomes."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        governor: QuotaGovernor | None = None,
        policy: AdmissionPolicy | None = None,
        loaded_local_models: Collection[str] | None = None,
        vram_probe_fn: VramProbeFn | None = None,
        clock: Callable[[], float] | None = None,
        initial_variant_exclusions: Collection[tuple[str, str]] | None = None,
        warehouse_signals: Mapping[str, Any] | None = None,
        routing_feedback: Mapping[str, Any] | None = None,
        observed_latencies: Mapping[Any, float] | None = None,
        quota_engine: Any = None,
    ) -> None:
        self._governor, self._quota_engine = governor, quota_engine
        self._policy = policy or load_admission_policy()
        self._clock = clock or time.time
        self._vram_probe_fn = vram_probe_fn
        self._lock = threading.Lock()
        self._loaded_local: set[str] | None = (
            {str(m).strip() for m in loaded_local_models if str(m).strip()}
            if loaded_local_models is not None
            else None
        )
        self._leases = LeaseBook()
        self._variants = VariantQuarantineBook()
        self.rolling = RollingOutcomeWindow(window_size=self._policy.rolling_window_size)
        self.rolling.seed_from_telemetry(
            warehouse_signals=warehouse_signals,
            routing_feedback=routing_feedback,
            observed_latencies=observed_latencies,
        )
        now = self._clock()
        for prov, up in initial_variant_exclusions or ():
            self.quarantine_variant(
                prov, up, reason="initial_exclusion", fault_class="SKIPPED_BY_MODALITY", now=now
            )

    @property
    def policy(self) -> AdmissionPolicy:
        """Return active catalog admission policy."""
        return self._policy

    def mark_reprobe_pending(self, key: str) -> None:
        """Arm single-flight re-probe gating for ``key`` once its backoff expires."""
        self._leases.mark_reprobe_pending(key)

    def refresh_local_vram(self, endpoint_url: str | None) -> set[str] | None:
        """Refresh resident local VRAM tags via injectable or read-only ``/api/ps`` probe."""
        probed = (self._vram_probe_fn or probe_vram_tags)(endpoint_url)
        if probed is not None:
            with self._lock:
                self._loaded_local = {str(m).strip() for m in probed if str(m).strip()}
        return probed

    def quarantine_variant(  # noqa: PLR0913
        self,
        provider: str,
        upstream_model: str,
        *,
        reason: str = "",
        fault_class: str = "UPSTREAM_MODEL_DEPRECATED",
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> bool:
        """Isolate one ``(provider, upstream_model)`` pair without affecting sibling models."""
        moment = self._clock() if now is None else float(now)
        ttl = (
            max(1.0, float(ttl_seconds))
            if ttl_seconds is not None
            else self._policy.variant_quarantine_ttl_seconds
        )
        return self._variants.quarantine(
            provider,
            upstream_model,
            reason=reason,
            fault_class=fault_class,
            expires_at=moment + ttl,
        )

    def clear_variant_quarantine(self, provider: str, upstream_model: str) -> bool:
        """Clear a variant quarantine once a model recovers cleanly."""
        return self._variants.clear(provider, upstream_model)

    def is_variant_quarantined(
        self, provider: str, upstream_model: str, *, now: float | None = None
    ) -> tuple[bool, str]:
        """Return ``(quarantined, fault_class)`` for one ``(provider, upstream_model)`` pair."""
        moment = self._clock() if now is None else float(now)
        return self._variants.check(provider, upstream_model, now=moment)

    def _effective_cloud_state(self, ident: Mapping[str, Any]) -> tuple[float, str, str, str]:
        return inspect_cloud_admission(
            self._governor,
            self._leases,
            ident,
            policy=self._policy,
            daily_scope=DAILY_QUOTA_CAP_SCOPE,
        )

    def _check_reprobe_gate(
        self, reprobe_key: str, *, qsrc: str, timeout_s: float | None, conc: int
    ) -> AdmissionDecision | None:
        return check_reprobe_gate(
            self._leases,
            reprobe_key,
            max_in_flight=self._policy.reprobe_max_in_flight,
            qsrc=qsrc,
            timeout_s=timeout_s,
            conc=conc,
        )

    def admit(  # noqa: PLR0913
        self,
        slot_entry: Mapping[str, Any],
        *,
        upstream_model: str | None = None,
        secret_ref_override: str | None = None,
        endpoint_url_override: str | None = None,
        is_cold_load: bool = False,
        base_timeout_seconds: float | None = None,
        cold_load_timeout_seconds: float | None = None,
        base_concurrency: int = 4,
    ) -> AdmissionDecision:
        """Decide read-before-dispatch eligibility combining VRAM, headers, leases, and outcomes."""
        now = self._clock()
        ident = slot_identity(
            slot_entry,
            upstream_model=upstream_model,
            secret_ref_override=secret_ref_override,
            endpoint_url_override=endpoint_url_override,
        )
        sid, fkey = ident["slot_id"], ident["fault_slot_id"]
        if self.is_variant_quarantined(ident["provider"], ident["upstream_model"], now=now)[0]:
            vkey = f"{ident['provider']}|{ident['upstream_model']}"
            return AdmissionDecision(
                False,
                "variant_quarantined",
                "variant",
                0.0,
                vkey,
                "catalog_fallback",
                False,
                None,
                base_timeout_seconds,
                0,
            )
        timeout_s = self.rolling.adaptive_timeout_seconds(
            sid,
            base_timeout=base_timeout_seconds,
            is_cold_load=is_cold_load,
            cold_load_timeout=cold_load_timeout_seconds,
            fault_key=fkey,
            policy=self._policy,
        )
        conc = self.rolling.adaptive_concurrency(
            sid, base_concurrency=base_concurrency, fault_key=fkey, policy=self._policy
        )
        if ident["is_local"]:
            with self._lock:
                loaded = set(self._loaded_local) if self._loaded_local is not None else None
            resident = is_tag_loaded_in_vram(ident["upstream_model"], loaded)
            return AdmissionDecision(
                True, "admitted", "none", 0.0, "", "local_vram", False, resident, timeout_s, 1
            )
        rem, ckey, scope, qsrc = self._effective_cloud_state(ident)
        if self._policy.hard_cooldown_gate and rem > 0.0:
            reason = "slot_timeout_cooling" if scope == "slot_timeout" else "pool_cooling"
            return AdmissionDecision(
                False, reason, scope or "pool", round(rem, 3), ckey, qsrc, False, None, timeout_s, 0
            )
        if self._quota_engine is not None:
            qdec = self._quota_engine.check_admission(
                slot_entry, upstream_model=ident["upstream_model"], now=now
            )
            if not qdec.admitted:
                qkey = f"{qdec.provider}:{qdec.upstream_model}:{qdec.blocking_window or 'quota'}"
                return AdmissionDecision(
                    False,
                    qdec.reason,
                    qdec.blocking_scope or "model",
                    round(qdec.retry_after_seconds, 3),
                    qkey,
                    "quota_engine",
                    False,
                    None,
                    timeout_s,
                    0,
                )
        for cand_key in reprobe_keys_for_identity(ident):
            if decision := self._check_reprobe_gate(
                cand_key, qsrc=qsrc, timeout_s=timeout_s, conc=conc
            ):
                return decision
        return AdmissionDecision(
            True, "admitted", "none", 0.0, "", qsrc, False, None, timeout_s, conc
        )

    @contextmanager
    def lease(
        self,
        slot_entry: Mapping[str, Any],
        *,
        decision: AdmissionDecision | None = None,
        secret_ref_override: str | None = None,
        endpoint_url_override: str | None = None,
    ) -> Iterator[None]:
        """Track active in-flight pool, host, and bounded re-probe leases."""
        ident = slot_identity(
            slot_entry,
            secret_ref_override=secret_ref_override,
            endpoint_url_override=endpoint_url_override,
        )
        rkey = decision.cooling_key if decision and decision.is_reprobe else ""
        kw = {
            "host": ident["host"],
            "pool_key": ident["pool_key"],
            "is_local": ident["is_local"],
            "reprobe_key": rkey,
        }
        self._leases.acquire(**kw)
        try:
            yield
        finally:
            self._leases.release(**kw)

    def record_outcome(  # noqa: PLR0913
        self,
        slot_entry: Mapping[str, Any],
        *,
        upstream_model: str | None = None,
        latency_ms: int = 0,
        succeeded: bool = True,
        timed_out: bool = False,
        status_code: int | None = None,
        failure_reason: str | None = None,
        fault_class: str | None = None,
        error_detail: str | None = None,
        fault_scope: str | None = None,
        dead_model: bool = False,
        rate_limited: bool = False,
        billing_required: bool = False,
        secret_ref_override: str | None = None,
        endpoint_url_override: str | None = None,
    ) -> str | None:
        """Apply three-scope fault isolation and rolling outcome updates after a call."""
        now = self._clock()
        ident = slot_identity(
            slot_entry,
            upstream_model=upstream_model,
            secret_ref_override=secret_ref_override,
            endpoint_url_override=endpoint_url_override,
        )
        scope, q_fc = resolve_outcome_fault_scope(
            slot_entry,
            effective_upstream=ident["upstream_model"],
            succeeded=succeeded,
            status_code=status_code,
            failure_reason=failure_reason,
            fault_class=fault_class,
            error_detail=error_detail,
            fault_scope=fault_scope,
            dead_model=dead_model,
            rate_limited=rate_limited,
            billing_required=billing_required,
            timed_out=timed_out,
        )
        if scope == "variant":
            self.quarantine_variant(
                ident["provider"],
                ident["upstream_model"],
                reason=str(error_detail or failure_reason or "variant_fault"),
                fault_class=q_fc,
                now=now,
            )
            return scope
        fkey, is_to = ident["fault_slot_id"], timed_out or scope == "timeout"
        was_reduced = (
            self.rolling.timeout_streak(fkey) >= 1
            or self.rolling.timeout_rate(fkey) >= self._policy.timeout_rate_degrade_threshold
        )
        if succeeded:
            self.clear_variant_quarantine(ident["provider"], ident["upstream_model"])
            self._leases.clear_reprobe_keys(*reprobe_keys_for_identity(ident))
        self.rolling.record(
            ident["slot_id"],
            latency_ms=latency_ms,
            timed_out=is_to,
            failed=not succeeded,
            status_code=status_code,
            timestamp=now,
            fault_key=fkey,
        )
        if is_to and not ident["is_local"]:
            backoff_s = self.rolling.timeout_backoff_seconds(
                fkey, slot_id=ident["slot_id"], concurrency_reduced=was_reduced, policy=self._policy
            )
            apply_governor_timeout_backoff(
                self._governor, self._leases, slot_entry, ident, backoff_seconds=backoff_s
            )
        return scope

    def snapshot(self) -> dict[str, Any]:
        """Return a compact, secret-and-PII-redacted admission state snapshot."""
        now = self._clock()
        with self._lock:
            loaded = sorted(self._loaded_local) if self._loaded_local is not None else None
        payload: dict[str, Any] = {
            "loaded_local_models": loaded,
            **self._leases.snapshot(),
            "quarantined_variants": self._variants.snapshot(now),
            "rolling_outcomes": self.rolling.snapshot(),
            "quota_governor": self._governor.status() if self._governor is not None else None,
        }
        return dict(redact_payload_values(payload, redact_pii=True))


__all__ = [
    "AdmissionDecision",
    "AdmissionPolicy",
    "RollingOutcomeWindow",
    "TelemetryAdmissionController",
    "VariantQuarantine",
    "VramProbeFn",
    "classify_fault_scope",
    "load_admission_policy",
]
