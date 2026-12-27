"""Verified-first ranking, honest bench labels, and cross-host lineage grouping."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.quota_parts.compute_cloud_signals import sample_count


def _tier(row: Mapping[str, Any]) -> int:
    if bool(row.get("discovered")):
        return 2
    return 0 if sample_count(row) > 0 else 1


def rank_provider_rows(rows: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    """Rank verified active slots, then unverified active slots, then discovered candidates."""
    ordered = sorted(
        rows,
        key=lambda row: (
            _tier(row),
            -float(row.get("pass_rate") or 0.0),
            -float(row.get("headroom_ratio") or 0.0),
            -float(row.get("token_efficiency") or 0.0),
            str(row.get("slot_id") or row.get("upstream_model") or ""),
        ),
    )
    return ordered[: max(1, cap)]


def top_slot_label(row: Mapping[str, Any]) -> str:
    """Render an honest top-slot label from verification and discovery state."""
    discovered = bool(row.get("discovered"))
    model = str(row.get("slot_id") or row.get("upstream_model") or "model")
    runs = sample_count(row)
    if discovered:
        return f"top discovered {model} (unverified)"
    if runs > 0:
        pct = int(round(float(row.get("pass_rate") or 0.0) * 100.0))
        return f"top verified {model} ({pct}% n={runs})"
    return f"top active {model} (unverified)"


def collect_cross_host_lineages(
    providers: Mapping[str, Sequence[Any]],
) -> list[dict[str, Any]]:
    """Group canonical lineages that appear on two or more distinct providers or hosts."""
    hosts_by_lineage: dict[str, set[str]] = {}
    providers_by_lineage: dict[str, set[str]] = {}
    for provider, rows in providers.items():
        if not isinstance(rows, Sequence) or isinstance(rows, str | bytes):
            continue
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            lineage = str(row.get("canonical_lineage") or "").strip()
            if not lineage:
                continue
            host = str(row.get("runtime_host") or provider).strip() or str(provider)
            hosts_by_lineage.setdefault(lineage, set()).add(host)
            providers_by_lineage.setdefault(lineage, set()).add(str(provider))
    grouped: list[dict[str, Any]] = []
    for lineage, provs in sorted(providers_by_lineage.items()):
        hosts = hosts_by_lineage.get(lineage, set())
        if max(len(provs), len(hosts)) <= 1:
            continue
        grouped.append(
            {
                "canonical_lineage": lineage,
                "providers": sorted(provs),
                "runtime_hosts": sorted(hosts),
            }
        )
    return grouped


def provider_failover_lineages(
    provider: str,
    rows: Sequence[Any],
    cross_host: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Return this provider's lineages that also have an alternate host elsewhere."""
    shared = {
        str(item.get("canonical_lineage") or "") for item in cross_host if isinstance(item, Mapping)
    }
    found: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        lineage = str(row.get("canonical_lineage") or "").strip()
        if lineage and lineage in shared and lineage not in found:
            found.append(lineage)
    _ = provider
    return found


def provider_bench_lines(
    provider: str,
    rows: Sequence[Any],
    *,
    ready_providers: Sequence[str] | None = None,
    cross_host: Sequence[Mapping[str, Any]] | None = None,
) -> list[str]:
    """Render one provider bench block with honest top-slot and failover labels."""
    if not rows or not isinstance(rows[0], Mapping):
        return []
    top = rows[0]
    headroom = float(top.get("headroom_ratio") or 0.0)
    live_ready = ready_providers is None or provider in set(ready_providers)
    status = "ready" if live_ready and headroom > 0.0 else "cooling"
    lines = [f"{provider}: {status}, headroom {headroom:.2f}, {top_slot_label(top)}"]
    failover = provider_failover_lineages(provider, rows, cross_host or ())
    if failover:
        lines.append(f"  Alternate-host lineages: {', '.join(failover)}")
    return lines


def format_cross_host_section(cross_host: Sequence[Mapping[str, Any]]) -> list[str]:
    """Render the dedicated cross-host failover lineage section."""
    if not cross_host:
        return ["Cross-host failover lineages: none"]
    lines = ["Cross-host failover lineages:"]
    for item in cross_host:
        lineage = str(item.get("canonical_lineage") or "")
        hosts = item.get("providers") or item.get("runtime_hosts") or []
        host_text = ", ".join(str(h) for h in hosts)
        lines.append(f"  {lineage}: {host_text}")
    return lines


__all__ = [
    "collect_cross_host_lineages",
    "format_cross_host_section",
    "provider_bench_lines",
    "provider_failover_lineages",
    "rank_provider_rows",
    "top_slot_label",
]
