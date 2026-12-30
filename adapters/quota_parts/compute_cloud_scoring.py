"""Smooth empirical posterior/UCB compute-cloud scoring and lineage failover helpers."""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from adapters.model_check_parts.model_lineage import derive_runtime_host, normalize_model_lineage
from adapters.model_check_parts.vram_routing import effective_expected_latency_ms
from adapters.quota_engine.compat_bridge import (
    engine_slot_headroom_and_signal,
    shared_quota_engine,
)
from adapters.quota_parts.compute_cloud_headroom import index_quota_rows, slot_headroom_ratio
from adapters.quota_parts.compute_cloud_policy import (
    ComputeCloudRoutingPolicy,
    clamp_ratio,
    load_compute_cloud_policy,
    token_efficiency,
)


def resolve_lineage_host_alternatives(
    primary: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    headroom_by_slot: Mapping[str, float] | None = None,
    sla_latency_ms: float | None = None,
    latency_by_slot: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Rank healthy alternate hosts that serve the same canonical lineage as ``primary``."""
    lineage = normalize_model_lineage(str(primary.get("upstream_model") or "") or None)
    primary_id = str(primary.get("model_id") or primary.get("slot_id") or "").strip()
    if not lineage:
        return []
    alts: list[dict[str, Any]] = []
    for entry in candidates:
        sid = str(entry.get("model_id") or entry.get("slot_id") or "").strip()
        other = normalize_model_lineage(str(entry.get("upstream_model") or "") or None)
        headroom = float((headroom_by_slot or {}).get(sid, 1.0))
        if not sid or sid == primary_id or other != lineage or headroom <= 0.0:
            continue
        latency = (latency_by_slot or {}).get(sid)
        sla_ok = (
            sla_latency_ms is None or latency is None or float(latency) <= float(sla_latency_ms)
        )
        alts.append(
            {
                "slot_id": sid,
                "provider": str(entry.get("provider") or "").strip(),
                "runtime_host": derive_runtime_host(
                    str(entry.get("provider") or ""),
                    slot_id=sid,
                    endpoint_url=str(entry.get("endpoint_url") or "") or None,
                ),
                "canonical_lineage": lineage,
                "headroom_ratio": round(headroom, 4),
                "sla_fit": bool(sla_ok),
            }
        )
    return sorted(
        alts,
        key=lambda row: (
            0 if row["sla_fit"] else 1,
            -float(row["headroom_ratio"]),
            str(row["slot_id"]),
        ),
    )


def posterior_quality_score(
    pass_rate: float | None,
    sample_count: int | None = None,
    *,
    calibrated_weight: float | None = None,
) -> float:
    """Compute a smooth Beta-Binomial UCB quality score blended with calibrated weight."""
    if pass_rate is None:
        mean = 0.5
        std = math.sqrt((mean * (1.0 - mean)) / 3.0)
        empirical = clamp_ratio(mean + 0.25 * std)
    elif sample_count is not None and sample_count > 0:
        n = float(sample_count)
        p = clamp_ratio(float(pass_rate))
        mean = (p * n + 1.0) / (n + 2.0)
        std = math.sqrt((mean * (1.0 - mean)) / (n + 3.0))
        empirical = clamp_ratio(mean + 0.25 * std)
    else:
        empirical = clamp_ratio(float(pass_rate))
    if calibrated_weight is None:
        return empirical
    return clamp_ratio(0.7 * empirical + 0.3 * clamp_ratio(float(calibrated_weight)))


def smooth_latency_fit(latency_ms: float | None, reference_ms: float | None) -> float:
    """Return a continuous latency fit in ``(0, 1]`` without sharp SLA step cliffs."""
    if latency_ms is None or latency_ms <= 0.0:
        return 0.5
    if reference_ms is None or reference_ms <= 0.0:
        return 0.5
    return clamp_ratio(1.0 / (1.0 + (float(latency_ms) / float(reference_ms))))


def compute_candidate_cloud_score(  # noqa: PLR0913
    *,
    quality: float | None,
    headroom_ratio: float,
    token_efficiency_score: float,
    latency_ms: float | None = None,
    sla_latency_ms: float | None = None,
    top_quality: float | None = None,
    sample_count: int | None = None,
    calibrated_weight: float | None = None,
    policy: ComputeCloudRoutingPolicy | None = None,
) -> float:
    """Compute a smooth posterior-weighted composite utility score from live telemetry."""
    del top_quality
    q = posterior_quality_score(quality, sample_count, calibrated_weight=calibrated_weight)
    pol = policy or load_compute_cloud_policy()
    if pol is None:
        return q
    h = clamp_ratio(float(headroom_ratio))
    e = clamp_ratio(float(token_efficiency_score))
    lat = smooth_latency_fit(latency_ms, sla_latency_ms)
    non_quality = pol.headroom_weight * h + pol.efficiency_weight * e + pol.latency_weight * lat
    return pol.quality_weight * q + q * non_quality


def _opt_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, int | float):
        return None
    return float(val)


def _opt_sample_count(row: Mapping[str, Any] | None) -> int | None:
    if not isinstance(row, Mapping):
        return None
    for key in ("capability_runs", "sample_count", "trial_count"):
        raw = row.get(key)
        if isinstance(raw, int | float) and not isinstance(raw, bool) and int(raw) > 0:
            return int(raw)
    return None


def _slot_raw_pass_rate(stats: Mapping[str, Any] | None) -> float | None:
    if not isinstance(stats, Mapping):
        return None
    for key in ("pass_rate", "capability_pass_rate"):
        parsed = _opt_float(stats.get(key))
        if parsed is not None:
            return parsed
    return None


def _slot_calibrated_weight(stats: Mapping[str, Any] | None) -> float | None:
    if not isinstance(stats, Mapping) or bool(stats.get("below_min_samples", False)):
        return None
    return _opt_float(stats.get("calibrated_weight"))


def _slot_health_tier(stats: Mapping[str, Any] | None) -> int:
    if not isinstance(stats, Mapping):
        return 0
    health = str(stats.get("health_status") or "healthy").strip().lower()
    reason = str(stats.get("failure_reason") or "").strip().lower()
    if health == "quarantined" or bool(stats.get("quarantined")):
        return 3
    if (
        "billing_required" in {health, reason}
        or bool(stats.get("billing_required"))
        or int(stats.get("billing_required_hits") or 0) > 0
    ):
        return 2
    if (
        health in {"rate_limited", "degraded", "unavailable"}
        or bool(stats.get("rate_limited"))
        or int(stats.get("rate_limit_hits") or 0) > 0
    ):
        return 1
    return 0


def _row_latency(
    sid: str,
    row: Mapping[str, Any] | None,
    entry: Mapping[str, Any] | None,
    *,
    loaded_local_models: Collection[str] | None,
    expected_batch_size: int,
) -> float | None:
    if loaded_local_models is not None:
        return effective_expected_latency_ms(
            sid,
            row,
            model_entry=entry,
            loaded_local_models=loaded_local_models,
            expected_batch_size=expected_batch_size,
        )
    if isinstance(row, Mapping):
        for key in ("warm_p50_ms", "latency_ms", "median_latency_ms", "cold_load_p50_ms"):
            parsed = _opt_float(row.get(key))
            if parsed is not None and parsed > 0.0:
                return parsed
    if isinstance(entry, Mapping):
        parsed = _opt_float(entry.get("latency_p95_ms"))
        if parsed is not None and parsed > 0.0:
            return parsed
    return None


def _latency_reference_ms(
    sla_latency_ms: float | None, latencies: Mapping[str, float | None]
) -> float | None:
    if sla_latency_ms is not None and sla_latency_ms > 0.0:
        return float(sla_latency_ms)
    observed = [float(v) for v in latencies.values() if v is not None and v > 0.0]
    if not observed:
        return None
    return math.sqrt(min(observed) * max(observed))


def _row_output_tokens(row: Mapping[str, Any] | None) -> float | None:
    if not isinstance(row, Mapping):
        return None
    return _opt_float(row.get("avg_output_tokens"))


def _apply_quota_engine_signals(
    known: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    headroom: dict[str, float],
    quota_engine: Any,
    stakes: str,
) -> dict[str, float]:
    active_engine = quota_engine if quota_engine is not None else shared_quota_engine()
    multipliers: dict[str, float] = {}
    for sid in known:
        eh, emult = engine_slot_headroom_and_signal(by_id[sid], engine=active_engine, stakes=stakes)
        headroom[sid] = min(headroom[sid], eh)
        multipliers[sid] = emult
    return multipliers


def rank_slots_with_compute_cloud(  # noqa: PLR0913
    slot_ids: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    stats_by_slot: Mapping[str, Mapping[str, Any]] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    admission_snapshot: Mapping[str, Any] | None = None,
    sla_latency_ms: float | None = None,
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    policy: ComputeCloudRoutingPolicy | None = None,
    quota_engine: Any = None,
    stakes: str = "standard",
) -> tuple[list[str], dict[str, float]]:
    """Rank admitted slots by smooth posterior compute-cloud utility and return headroom."""
    pol = policy or load_compute_cloud_policy()
    quota_rows = index_quota_rows(quota_state)
    stats = stats_by_slot or {}
    known = [sid for sid in slot_ids if sid in by_id]
    headroom = {
        sid: slot_headroom_ratio(by_id[sid], quota_rows, admission_snapshot) for sid in known
    }
    engine_multipliers = _apply_quota_engine_signals(known, by_id, headroom, quota_engine, stakes)
    latencies = {
        sid: _row_latency(
            sid,
            stats.get(sid),
            by_id.get(sid),
            loaded_local_models=loaded_local_models,
            expected_batch_size=expected_batch_size,
        )
        for sid in known
    }
    ref_ms = _latency_reference_ms(sla_latency_ms, latencies)
    baseline = pol.target_output_tokens_baseline if pol is not None else 1
    scored: list[tuple[int, int, float, int, str]] = []
    for index, sid in enumerate(known):
        row = stats.get(sid) if isinstance(stats.get(sid), Mapping) else {}
        h_ratio = headroom.get(sid, 1.0)
        score = compute_candidate_cloud_score(
            quality=_slot_raw_pass_rate(row),
            headroom_ratio=h_ratio,
            token_efficiency_score=token_efficiency(_row_output_tokens(row), baseline),
            latency_ms=latencies.get(sid),
            sla_latency_ms=ref_ms,
            sample_count=_opt_sample_count(row),
            calibrated_weight=_slot_calibrated_weight(row),
            policy=pol,
        ) * engine_multipliers.get(sid, 1.0)
        scored.append((_slot_health_tier(row), int(h_ratio <= 0.0), -score, index, sid))
    return [sid for *_prefix, sid in sorted(scored)], headroom


def failover_cooling_lineage_host(  # noqa: PLR0913
    primary_id: str,
    ranked: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    headroom: Mapping[str, float],
    *,
    policy: ComputeCloudRoutingPolicy | None = None,
    sla_latency_ms: float | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Fail over a cooling or low-headroom primary host to a healthy same-lineage alternate."""
    pol = policy or load_compute_cloud_policy()
    floor = pol.min_headroom_ratio_floor if pol is not None else 0.0
    primary = by_id.get(primary_id, {})
    alts = resolve_lineage_host_alternatives(
        primary,
        [by_id[sid] for sid in ranked if sid in by_id],
        headroom_by_slot=headroom,
        sla_latency_ms=sla_latency_ms,
    )
    if float(headroom.get(primary_id, 1.0)) >= floor or not alts:
        return primary_id, alts
    return str(alts[0]["slot_id"]), alts


__all__ = [
    "compute_candidate_cloud_score",
    "failover_cooling_lineage_host",
    "load_compute_cloud_policy",
    "posterior_quality_score",
    "rank_slots_with_compute_cloud",
    "resolve_lineage_host_alternatives",
    "slot_headroom_ratio",
    "smooth_latency_fit",
]
