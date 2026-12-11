"""Capability-label and onboarding-profile catalog loaders."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .namespace import live_contract

DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH = Path("catalogs/model_capabilities.json")
DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH = Path("catalogs/onboarding_profiles.json")
_CAPABILITY_LABEL_KEYS = (
    "runtime_class",
    "provider_family",
    "workflow_roles",
    "strengths",
    "speed_tier",
    "cost_profile",
)


def _read_optional_json_dict(path: Path) -> Mapping[str, Any] | None:
    """Read an optional UTF-8 JSON object from disk, returning None when absent or malformed."""
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _extract_catalog_list(
    source: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    collection_key: str,
    catalog_path: Path,
) -> list[Mapping[str, Any]]:
    """Resolve an optional mapping, sequence, or disk JSON catalog into entry mappings."""
    resolved = _read_optional_json_dict(catalog_path) if source is None else source
    if resolved is None:
        return []
    raw_items = (
        resolved.get(collection_key, []) if isinstance(resolved, Mapping) else list(resolved)
    )
    if not isinstance(raw_items, list):
        return []
    return [item for item in raw_items if isinstance(item, Mapping)]


def load_model_capabilities_map(
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    catalog_path: Path = DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH,
) -> dict[str, dict[str, Any]]:
    """Index normalized capability labels by ``model_id`` from a mapping, list, or disk catalog."""
    indexed: dict[str, dict[str, Any]] = {}
    for item in _extract_catalog_list(model_capabilities, "model_capabilities", catalog_path):
        mid = str(item.get("model_id", "")).strip()
        labels = {key: item[key] for key in _CAPABILITY_LABEL_KEYS if key in item}
        if mid and labels:
            indexed[mid] = labels
    return indexed


def load_onboarding_profiles_map(
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    *,
    catalog_path: Path = DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
) -> dict[tuple[str, str], Mapping[str, Any]]:
    """Index centralized onboarding profiles by ``(entity_catalog, entity_id)``."""
    indexed: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in _extract_catalog_list(onboarding_profiles, "profiles", catalog_path):
        cat = str(item.get("entity_catalog", "")).strip()
        eid = str(item.get("entity_id", "")).strip()
        if cat and eid:
            indexed[(cat, eid)] = item
    return indexed


def _extract_catalog_setup_steps(
    catalog_entry: Mapping[str, Any] | None,
    *,
    adapter_id: str | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> tuple[str, ...]:
    """Extract affirmative setup steps from centralized profiles or a legacy inline entry."""
    guidance: Mapping[str, Any] | None = None
    if isinstance(catalog_entry, Mapping):
        raw_inline = catalog_entry.get("onboarding_guidance")
        if isinstance(raw_inline, Mapping):
            guidance = raw_inline
    resolved_id = (
        adapter_id.strip()
        if isinstance(adapter_id, str) and adapter_id.strip()
        else (
            str(catalog_entry.get("id", "")).strip() if isinstance(catalog_entry, Mapping) else ""
        )
    )
    if guidance is None and resolved_id:
        profiles = live_contract("load_onboarding_profiles_map")(onboarding_profiles)
        guidance = profiles.get(("secrets.json", resolved_id))
    if not isinstance(guidance, Mapping):
        return ()
    raw_steps = guidance.get("setup_steps", [])
    if not isinstance(raw_steps, list):
        return ()
    return tuple(str(step).strip() for step in raw_steps if isinstance(step, str) and step.strip())
