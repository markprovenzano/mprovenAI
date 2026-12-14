"""Variant parsing, scoreboard labeling, and paused-slot sweep helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def parse_variant_specs(raw_variants: Sequence[str]) -> list[tuple[str, str]]:
    """Parse repeatable ``SLOT_ID=UPSTREAM_MODEL`` flags into deduplicated pairs."""
    specs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_variants:
        text = str(item).strip()
        if "=" not in text:
            raise ValueError(f"variant {item!r} must follow SLOT_ID=UPSTREAM_MODEL format")
        slot_id, upstream = (part.strip() for part in text.split("=", maxsplit=1))
        if not slot_id or not upstream:
            raise ValueError(f"variant {item!r} requires non-blank slot_id and upstream_model")
        pair = (slot_id, upstream)
        if pair not in seen:
            seen.add(pair)
            specs.append(pair)
    return specs


def format_variant_label(slot_id: str, upstream_model: str | None) -> str:
    """Format scoreboard row label ``slot_id[upstream_model]`` when overridden."""
    clean_slot = slot_id.strip()
    clean_up = upstream_model.strip() if isinstance(upstream_model, str) else ""
    return f"{clean_slot}[{clean_up}]" if clean_up else clean_slot


def paused_slot_ids(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> set[str]:
    """Return all cataloged ``model_id`` entries marked ``status='paused'``."""
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return set()
    return {
        str(entry["model_id"]).strip()
        for entry in raw
        if isinstance(entry, Mapping)
        and str(entry.get("model_id") or "").strip()
        and str(entry.get("status", "")).strip() == "paused"
    }


def unpause_explicit_for_probe(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    allowed_ids: set[str],
) -> Mapping[str, Any] | Sequence[Mapping[str, Any]]:
    """Return an in-memory copy with explicitly requested paused slots probeable."""
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return models_catalog
    copied = [
        {**entry, "status": "planned"}
        if isinstance(entry, Mapping)
        and str(entry.get("status", "")).strip() == "paused"
        and str(entry.get("model_id", "")).strip() in allowed_ids
        else entry
        for entry in raw
    ]
    return {**models_catalog, "models": copied} if isinstance(models_catalog, Mapping) else copied


def exclude_paused_defaults(
    slots: list[str], paused_ids: set[str], explicit_union: Sequence[str]
) -> list[str]:
    """Filter paused slots from default sweeps unless explicitly requested."""
    if explicit_union or not paused_ids:
        return slots
    return [slot_id for slot_id in slots if slot_id not in paused_ids]


def resolve_selected_labels(
    discovery: Mapping[str, Any], variant_specs: Sequence[tuple[str, str]]
) -> list[str]:
    """Build display slot labels across explicit base slots and variant overrides."""
    if not variant_specs:
        return list(discovery["selected_slots"])
    ready_set = set(discovery["all_ready_slots"])
    return [
        *discovery["explicit_base_slots"],
        *(
            format_variant_label(slot_id, up)
            for slot_id, up in variant_specs
            if slot_id in ready_set
        ),
    ]
