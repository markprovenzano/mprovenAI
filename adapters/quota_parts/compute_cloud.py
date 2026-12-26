"""Headroom-aware compute-cloud lineage failover and composite candidate scoring."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.model_check_parts.model_lineage import derive_runtime_host, normalize_model_lineage
from adapters.quota_parts.compute_cloud_bench import (
    attach_compute_cloud_doctor_report,
    build_provider_model_bench,
    format_compute_cloud_bench,
    slot_headroom_ratio,
)
from adapters.quota_parts.compute_cloud_headroom import index_quota_rows
from adapters.quota_parts.compute_cloud_policy import (
    ComputeCloudRoutingPolicy,
    latency_fit,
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


def compute_candidate_cloud_score(  # noqa: PLR0913
    *,
    quality: float,
    headroom_ratio: float,
    token_efficiency_score: float,
    latency_ms: float | None = None,
    sla_latency_ms: float | None = None,
    top_quality: float | None = None,
    policy: ComputeCloudRoutingPolicy | None = None,
) -> float:
    """Compute a deterministic composite utility score from catalog weights and live telemetry."""
    pol = policy or load_compute_cloud_policy()
    if pol is None:
        return float(quality)
    q = max(0.0, float(quality))
    h = max(0.0, min(1.0, float(headroom_ratio)))
    e = max(0.0, min(1.0, float(token_efficiency_score)))
    lat = latency_fit(latency_ms, sla_latency_ms)
    in_band = top_quality is None or q + 1e-12 >= float(top_quality) - pol.pareto_band_margin
    if in_band:
        return (
            pol.quality_weight * q
            + pol.headroom_weight * h
            + pol.efficiency_weight * e
            + pol.latency_weight * lat
        )
    return pol.quality_weight * q + (pol.latency_weight * lat * 0.01)


def _slot_quality(stats: Mapping[str, Any] | None) -> float:
    row = stats if isinstance(stats, Mapping) else {}
    raw = row.get("pass_rate", row.get("capability_pass_rate"))
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else 0.75


def _row_latency(row: Mapping[str, Any] | None) -> float | None:
    if not isinstance(row, Mapping):
        return None
    for key in ("latency_ms", "median_latency_ms", "warm_p50_ms"):
        raw = row.get(key)
        if isinstance(raw, int | float) and not isinstance(raw, bool):
            return float(raw)
    return None


def _row_output_tokens(row: Mapping[str, Any] | None) -> float | None:
    raw = row.get("avg_output_tokens") if isinstance(row, Mapping) else None
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else None


def rank_slots_with_compute_cloud(  # noqa: PLR0913
    slot_ids: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    stats_by_slot: Mapping[str, Mapping[str, Any]] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    admission_snapshot: Mapping[str, Any] | None = None,
    sla_latency_ms: float | None = None,
    policy: ComputeCloudRoutingPolicy | None = None,
) -> tuple[list[str], dict[str, float]]:
    """Rank admitted slots by compute-cloud score and return per-slot headroom ratios."""
    pol = policy or load_compute_cloud_policy()
    quota_rows = index_quota_rows(quota_state)
    stats = stats_by_slot or {}
    known = [sid for sid in slot_ids if sid in by_id]
    headroom = {
        sid: slot_headroom_ratio(by_id[sid], quota_rows, admission_snapshot) for sid in known
    }
    qualities = {sid: _slot_quality(stats.get(sid)) for sid in known}
    top_q = max(qualities.values()) if qualities else 0.0
    baseline = pol.target_output_tokens_baseline if pol is not None else 1
    scored: list[tuple[float, int, str]] = []
    for index, sid in enumerate(known):
        row = stats.get(sid) if isinstance(stats.get(sid), Mapping) else {}
        score = compute_candidate_cloud_score(
            quality=qualities.get(sid, 0.0),
            headroom_ratio=headroom.get(sid, 1.0),
            token_efficiency_score=token_efficiency(_row_output_tokens(row), baseline),
            latency_ms=_row_latency(row),
            sla_latency_ms=sla_latency_ms,
            top_quality=top_q,
            policy=pol,
        )
        scored.append((-score, index, sid))
    return [sid for _score, _idx, sid in sorted(scored)], headroom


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
    "attach_compute_cloud_doctor_report",
    "build_provider_model_bench",
    "compute_candidate_cloud_score",
    "format_compute_cloud_bench",
    "failover_cooling_lineage_host",
    "load_compute_cloud_policy",
    "rank_slots_with_compute_cloud",
    "resolve_lineage_host_alternatives",
    "slot_headroom_ratio",
]
