"""Declarative outage watchlist policy loader backed by ``catalogs/resilience.json``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_RESILIENCE_PATH = Path("catalogs/resilience.json")
_HTTP_ERROR_MIN = 400
_HTTP_ERROR_MAX = 599


@dataclass(frozen=True)
class OutageWatchlistPolicy:
    """Declarative backoff schedule and bounded probe settings from ``catalogs/resilience.json``."""

    backoff_schedule_seconds: tuple[int, ...] = (21600, 86400, 259200)
    probe_max_tokens: int = 8
    probe_timeout_seconds: int = 15
    watchlist_max_probes_per_sweep: int = 3
    outage_status_codes: frozenset[int] = frozenset({404, 502, 503, 504})
    outage_failure_reasons: frozenset[str] = frozenset(
        {
            "model_unavailable",
            "provider_timeout",
            "endpoint_unreachable",
            "http_404",
            "http_502",
            "http_503",
            "http_504",
        }
    )
    outage_fault_classes: frozenset[str] = frozenset(
        {"UPSTREAM_PROVIDER_FAULT", "UPSTREAM_MODEL_DEPRECATED"}
    )


def _pos_int_tuple(raw: Any, fallback: tuple[int, ...]) -> tuple[int, ...]:
    if not isinstance(raw, list) or not raw:
        return fallback
    vals = tuple(int(v) for v in raw if isinstance(v, int) and not isinstance(v, bool) and v >= 1)
    return vals or fallback


def _int_set(raw: Any, fallback: frozenset[int]) -> frozenset[int]:
    if not isinstance(raw, list) or not raw:
        return fallback
    vals = frozenset(
        int(v)
        for v in raw
        if isinstance(v, int)
        and not isinstance(v, bool)
        and _HTTP_ERROR_MIN <= v <= _HTTP_ERROR_MAX
    )
    return vals or fallback


def _str_set(raw: Any, fallback: frozenset[str], *, upper: bool = False) -> frozenset[str]:
    if not isinstance(raw, list) or not raw:
        return fallback
    items = [str(v).strip() for v in raw if str(v).strip()]
    return frozenset(v.upper() if upper else v.lower() for v in items) or fallback


def outage_watchlist_policy_from_catalog(
    catalog: Mapping[str, Any] | None,
) -> OutageWatchlistPolicy:
    """Extract active ``outage_watchlist_policy`` from a parsed resilience catalog."""
    d = OutageWatchlistPolicy()
    entries = catalog.get("resilience") if isinstance(catalog, Mapping) else None
    if not isinstance(entries, list):
        return d
    for entry in entries:
        if not isinstance(entry, Mapping) or str(entry.get("status") or "") != "active":
            continue
        raw = entry.get("outage_watchlist_policy")
        if not isinstance(raw, Mapping):
            continue
        tok = raw.get("probe_max_tokens")
        tout = raw.get("probe_timeout_seconds")
        max_p = raw.get("watchlist_max_probes_per_sweep")
        return OutageWatchlistPolicy(
            backoff_schedule_seconds=_pos_int_tuple(
                raw.get("backoff_schedule_seconds"), d.backoff_schedule_seconds
            ),
            probe_max_tokens=int(tok)
            if isinstance(tok, int) and not isinstance(tok, bool) and tok >= 1
            else d.probe_max_tokens,
            probe_timeout_seconds=int(tout)
            if isinstance(tout, int) and not isinstance(tout, bool) and tout >= 1
            else d.probe_timeout_seconds,
            watchlist_max_probes_per_sweep=int(max_p)
            if isinstance(max_p, int) and not isinstance(max_p, bool) and max_p >= 1
            else d.watchlist_max_probes_per_sweep,
            outage_status_codes=_int_set(raw.get("outage_status_codes"), d.outage_status_codes),
            outage_failure_reasons=_str_set(
                raw.get("outage_failure_reasons"), d.outage_failure_reasons
            ),
            outage_fault_classes=_str_set(
                raw.get("outage_fault_classes"), d.outage_fault_classes, upper=True
            ),
        )
    return d


def load_outage_watchlist_policy(
    path: Path | None = None, *, catalog: Mapping[str, Any] | None = None
) -> OutageWatchlistPolicy:
    """Load declarative ``outage_watchlist_policy`` from ``catalogs/resilience.json``."""
    if isinstance(catalog, Mapping):
        return outage_watchlist_policy_from_catalog(catalog)
    target = path or DEFAULT_RESILIENCE_PATH
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return OutageWatchlistPolicy()
    return outage_watchlist_policy_from_catalog(parsed if isinstance(parsed, Mapping) else None)


__all__ = [
    "DEFAULT_RESILIENCE_PATH",
    "OutageWatchlistPolicy",
    "load_outage_watchlist_policy",
    "outage_watchlist_policy_from_catalog",
]
