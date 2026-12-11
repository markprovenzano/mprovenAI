"""Shared onboarding catalog paths, JSON reads, and serialized hygiene checks."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import scan_text_for_secrets
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector

ONBOARDING_PRESETS_CATALOG_PATH = Path("catalogs/onboarding_presets.json")
ONBOARDING_PRESETS_SCHEMA_PATH = Path("catalogs/schemas/onboarding_presets.json")
ONBOARDING_PROFILES_CATALOG_PATH = Path("catalogs/onboarding_profiles.json")
ONBOARDING_PROFILES_SCHEMA_PATH = Path("catalogs/schemas/onboarding_profiles.json")
MODEL_CAPABILITIES_CATALOG_PATH = Path("catalogs/model_capabilities.json")
MODEL_CAPABILITIES_SCHEMA_PATH = Path("catalogs/schemas/model_capabilities.json")
SECRETS_CATALOG_PATH = Path("catalogs/secrets.json")
GATES_CATALOG_PATH = Path("catalogs/gates.json")
REDACTED_INPUT_PLACEHOLDER = "[REDACTED_SECRET]"

SECRET_HELPER_FIELDS: frozenset[str] = frozenset(
    {"secret_adapter_id", "secret_scope", "secret_key_name"}
)


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a UTF-8 JSON object from disk."""
    if not path.is_file():
        return None, f"catalog file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


def _load_secrets_adapters(base_dir: Path) -> tuple[dict[str, Mapping[str, Any]], list[str]]:
    """Load cataloged secret adapters keyed by ``id`` from ``catalogs/secrets.json``."""
    data, err = _read_json_object(base_dir / SECRETS_CATALOG_PATH)
    if err is not None or data is None:
        return {}, [err or "secrets catalog unavailable"]
    adapters = {
        str(item["id"]).strip(): item
        for item in data.get("adapters", [])
        if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    return adapters, []


def _check_serialized_hygiene(label: str, data: Mapping[str, Any]) -> list[str]:
    """Run framing, drift, and secret checks on a serialized catalog mapping."""
    serialized = json.dumps(data, sort_keys=True)
    errors: list[str] = []
    for desc, hits in (
        ("negative framing hits", negative_framing_detector(serialized)),
        ("stateful drift hits", stateful_drift_detector(serialized)),
        ("secret scan hits", scan_text_for_secrets(serialized)),
    ):
        if hits:
            errors.append(f"{label}: {desc} {hits}")
    return errors


def _load_onboarding_profiles_index(base_dir: Path) -> dict[tuple[str, str], Mapping[str, Any]]:
    """Defensively index centralized onboarding profiles by ``(entity_catalog, entity_id)``."""
    data, err = _read_json_object(base_dir / ONBOARDING_PROFILES_CATALOG_PATH)
    if err is not None or data is None:
        return {}
    indexed: dict[tuple[str, str], Mapping[str, Any]] = {}
    for item in data.get("profiles", []):
        if not isinstance(item, Mapping):
            continue
        cat = str(item.get("entity_catalog", "")).strip()
        eid = str(item.get("entity_id", "")).strip()
        if cat and eid:
            indexed[(cat, eid)] = item
    return indexed
