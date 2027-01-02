"""Catalog and warehouse indexing helpers for offline drain discovery selection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.quota_engine.catalog import normalize_upstream_model_key
from adapters.quota_engine.drain.helpers import slot_canonical_provider
from adapters.quota_engine.engine import UnifiedQuotaEngine


def base_slot_by_canonical_provider(
    eligible_models: Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    """Map each canonical non-local provider to its first eligible catalog base slot."""
    by_prov: dict[str, Mapping[str, Any]] = {}
    for slot in eligible_models:
        prov = slot_canonical_provider(slot)
        if prov and prov != "local_gpu":
            by_prov.setdefault(prov, slot)
    return by_prov


def all_catalog_entries(
    eligible_models: Sequence[Mapping[str, Any]],
    all_catalog_models: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    """Combine full catalog entries (including paused slots) with eligible drain slots."""
    raw = (
        all_catalog_models.get("models", [])
        if isinstance(all_catalog_models, Mapping)
        else (all_catalog_models or ())
    )
    entries = (
        [m for m in raw if isinstance(m, Mapping)]
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes)
        else []
    )
    return [*entries, *eligible_models] if entries else list(eligible_models)


def load_funnel_excluded_warehouse_keys(
    root: Path, *, analytics_db_path: Path | str | None = None
) -> set[tuple[str, str]]:
    """Exclude fully sampled or zero-pass warehouse models while admitting partial passes."""
    from adapters.onboarding_parts import model_onboard_warehouse as mow  # noqa: PLC0415
    from adapters.onboarding_parts.model_onboard_exclusions import (  # noqa: PLC0415
        aggregate_dossier_rows,
    )

    db_path = mow.resolve_onboard_warehouse_path(root, analytics_db_path)
    if db_path is None:
        return set()
    min_samples, _ = mow.resolve_warehouse_graduation_floors(root)
    rows = mow.read_warehouse_dossier_rows(db_path)
    excluded: set[tuple[str, str]] = {
        (str(it["provider"]).strip().lower(), normalize_upstream_model_key(it["upstream_model"]))
        for it in aggregate_dossier_rows(rows)
        if (cnt := int(it.get("sample_count") or 0)) > 0
        and (cnt >= min_samples or float(it.get("weighted_pass") or 0.0) <= 0.0)
    }
    for row in rows:
        pl = str(row.get("provider") or "").strip().lower()
        uk = normalize_upstream_model_key(str(row.get("upstream_model") or ""))
        canon = canonical_provider_key(pl, slot_id=str(row.get("slot_id") or "") or None) or pl
        if pl and (canon, uk) in excluded:
            excluded.add((pl, uk))
    return excluded


def index_cataloged_by_canonical(
    cataloged_map: dict[str, set[str]], catalog_entries: Sequence[Mapping[str, Any]]
) -> None:
    """Populate canonical provider keys in ``cataloged_map`` from catalog model entries."""
    for slot in catalog_entries:
        up = str(slot.get("upstream_model") or "").strip()
        if up and (cp := slot_canonical_provider(slot)):
            cataloged_map.setdefault(cp, set()).add(normalize_upstream_model_key(up))


def expand_cataloged_aliases(
    engine: UnifiedQuotaEngine, canon_prov: str, cat_set: set[str]
) -> set[str]:
    """Expand cataloged upstream IDs with canonical IDs and aliases from provider_quotas.json."""
    expanded = {normalize_upstream_model_key(m) for m in cat_set if str(m).strip()}
    spec = engine.catalog.get_provider(canon_prov)
    if spec is None or not expanded:
        return expanded
    for ovr in spec.model_overrides:
        keys = {
            normalize_upstream_model_key(ovr.upstream_model),
            *(normalize_upstream_model_key(a) for a in ovr.aliases),
        }
        if keys & expanded:
            expanded.update(keys)
    return expanded


__all__ = [
    "all_catalog_entries",
    "base_slot_by_canonical_provider",
    "expand_cataloged_aliases",
    "index_cataloged_by_canonical",
    "load_funnel_excluded_warehouse_keys",
]
