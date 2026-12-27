"""Verified-first ranking, honest bench labels, and cross-host lineage grouping."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.quota_parts.compute_cloud_signals import sample_count

_ACTIVE_STATUS = "active"
_EXCLUDED_STATUSES: frozenset[str] = frozenset({"paused", "retired"})
_TEMPLATE_PROVIDERS: frozenset[str] = frozenset({"litellm", "openai_compatible_cloud"})
_TEMPLATE_SLOT_IDS: frozenset[str] = frozenset({"local_openai_compatible_workstation"})


def is_concrete_endpoint(raw_url: Any) -> bool:
    """Return True when ``raw_url`` is an HTTP(S) URL free of angle-bracket placeholders."""
    if not isinstance(raw_url, str):
        return False
    url = raw_url.strip()
    return (
        bool(url) and url.startswith(("http://", "https://")) and "<" not in url and ">" not in url
    )


def is_template_placeholder(entry: Mapping[str, Any]) -> bool:
    """Return True for unconfigured gateway or legacy template slots."""
    provider = str(entry.get("provider") or "").strip().lower()
    adapter_type = str(entry.get("adapter_type") or "").strip().lower()
    sid = str(entry.get("model_id") or "").strip().lower()
    reason = str(entry.get("status_reason") or "").strip().lower()
    return (
        provider in _TEMPLATE_PROVIDERS
        or adapter_type == "litellm"
        or sid in _TEMPLATE_SLOT_IDS
        or reason == "legacy_alias"
    )


def is_slot_bench_eligible(
    entry: Mapping[str, Any],
    *,
    ready_ids: set[str] | None,
    upstream_override: str | None,
    chat_checker: Callable[[str, str], bool],
) -> bool:
    """Keep non-paused, non-retired ready or concrete configured slots eligible for the bench."""
    status = str(entry.get("status") or "").strip().lower()
    if status in _EXCLUDED_STATUSES:
        return False
    sid = str(entry.get("model_id") or "").strip()
    provider = str(entry.get("provider") or "unspecified").strip() or "unspecified"
    upstream = (upstream_override or str(entry.get("upstream_model") or "")).strip()
    if upstream and not chat_checker(upstream, provider):
        return False
    if ready_ids is not None:
        return sid in ready_ids or status == _ACTIVE_STATUS
    if status == _ACTIVE_STATUS:
        return True
    return (
        not is_template_placeholder(entry)
        and is_concrete_endpoint(entry.get("endpoint_url"))
        and bool(upstream)
    )


def ready_slot_id_set(
    ready_local_slots: Sequence[str] | None,
    ready_cloud_slots: Sequence[str] | None,
    ready_slot_ids: Sequence[str] | None,
) -> set[str] | None:
    """Combine doctor ready slot lists into a set, or return None for standalone calls."""
    if ready_slot_ids is None and ready_local_slots is None and ready_cloud_slots is None:
        return None
    found = [str(item).strip() for item in (ready_slot_ids or ()) if str(item).strip()]
    found.extend(str(item).strip() for item in (ready_local_slots or ()) if str(item).strip())
    found.extend(str(item).strip() for item in (ready_cloud_slots or ()) if str(item).strip())
    return set(found)


def ready_provider_pools(
    ranked: Mapping[str, list[dict[str, Any]]],
    ready_ids: set[str] | None,
) -> list[str]:
    """Return sorted providers that have positive headroom and an eligible ready slot."""
    ready: list[str] = []
    for prov, rows in ranked.items():
        live = any(float(row.get("headroom_ratio") or 0.0) > 0.0 for row in rows)
        if ready_ids is None:
            if live:
                ready.append(prov)
            continue
        slot_ready = any(str(row.get("slot_id") or "") in ready_ids for row in rows)
        if live and slot_ready:
            ready.append(prov)
    return sorted(ready)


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
    if headroom <= 0.0:
        status = "cooling"
    elif live_ready:
        status = "ready"
    else:
        status = "standby"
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
    "is_concrete_endpoint",
    "is_slot_bench_eligible",
    "is_template_placeholder",
    "provider_bench_lines",
    "provider_failover_lineages",
    "rank_provider_rows",
    "ready_provider_pools",
    "ready_slot_id_set",
    "top_slot_label",
]
