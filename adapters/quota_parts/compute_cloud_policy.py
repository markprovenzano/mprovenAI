"""Declarative compute-cloud routing policy loader and numeric helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.quota_parts.policy import DEFAULT_RESILIENCE_CATALOG_PATH
from mprovenAI.harness.catalog_hygiene import load_catalog_payload


@dataclass(frozen=True)
class ComputeCloudRoutingPolicy:
    """Catalog weights and bounds for headroom-aware compute-cloud routing."""

    quality_weight: float
    headroom_weight: float
    efficiency_weight: float
    latency_weight: float
    pareto_band_margin: float
    min_headroom_ratio_floor: float
    target_output_tokens_baseline: int
    max_bench_models_per_provider: int


def _num(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return float(raw)


def _pos_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return None
    return raw


def parse_compute_cloud_policy(raw: Mapping[str, Any] | None) -> ComputeCloudRoutingPolicy | None:
    """Parse a catalog ``compute_cloud_routing_policy`` mapping when every bound is present."""
    if not isinstance(raw, Mapping):
        return None
    weights = (
        _num(raw.get("quality_weight")),
        _num(raw.get("headroom_weight")),
        _num(raw.get("efficiency_weight")),
        _num(raw.get("latency_weight")),
        _num(raw.get("pareto_band_margin")),
        _num(raw.get("min_headroom_ratio_floor")),
    )
    baseline = _pos_int(raw.get("target_output_tokens_baseline"))
    bench_cap = _pos_int(raw.get("max_bench_models_per_provider"))
    if any(item is None for item in weights) or baseline is None or bench_cap is None:
        return None
    return ComputeCloudRoutingPolicy(
        quality_weight=float(weights[0] or 0.0),
        headroom_weight=float(weights[1] or 0.0),
        efficiency_weight=float(weights[2] or 0.0),
        latency_weight=float(weights[3] or 0.0),
        pareto_band_margin=float(weights[4] or 0.0),
        min_headroom_ratio_floor=float(weights[5] or 0.0),
        target_output_tokens_baseline=baseline,
        max_bench_models_per_provider=bench_cap,
    )


def load_compute_cloud_policy(
    catalog: Mapping[str, Any] | None = None,
    *,
    catalog_path: Path | None = None,
) -> ComputeCloudRoutingPolicy | None:
    """Load the active resilience ``compute_cloud_routing_policy`` block."""
    doc = catalog
    if doc is None:
        loaded, err = load_catalog_payload(catalog_path or DEFAULT_RESILIENCE_CATALOG_PATH)
        doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    entries = doc.get("resilience") if isinstance(doc, Mapping) else None
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "").strip() != "active":
            continue
        parsed = parse_compute_cloud_policy(entry.get("compute_cloud_routing_policy"))
        if parsed is not None:
            return parsed
    return None


def clamp_ratio(value: float) -> float:
    """Clamp a numeric ratio into ``[0.0, 1.0]``."""
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else value


def token_efficiency(observed_output_tokens: float | None, baseline: int) -> float:
    """Score token efficiency from observed passing output tokens versus the catalog baseline."""
    if observed_output_tokens is None or observed_output_tokens <= 0.0:
        return 1.0
    return clamp_ratio(float(baseline) / float(observed_output_tokens))


def latency_fit(latency_ms: float | None, budget_ms: float | None) -> float:
    """Score SLA latency fit as ``1.0`` inside budget and a declining ratio beyond it."""
    if latency_ms is None or latency_ms <= 0.0:
        return 1.0
    if budget_ms is None or budget_ms <= 0.0:
        return 1.0
    return clamp_ratio(float(budget_ms) / float(latency_ms))


__all__ = [
    "ComputeCloudRoutingPolicy",
    "clamp_ratio",
    "latency_fit",
    "load_compute_cloud_policy",
    "parse_compute_cloud_policy",
    "token_efficiency",
]
