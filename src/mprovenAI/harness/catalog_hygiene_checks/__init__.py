"""Shared catalog paths and loop-stage constants for hygiene checks."""

from pathlib import Path
from typing import Any

META_CATALOG_PATH = Path("catalogs/meta.json")


GATES_CATALOG_PATH = Path("catalogs/gates.json")


HARNESSES_CATALOG_PATH = Path("catalogs/harnesses.json")


LOOP_TOPOLOGIES_CATALOG_PATH = Path("catalogs/loop_topologies.json")


ROADMAP_CATALOG_PATH = Path("catalogs/roadmap.json")


ROADMAP_COMPLETED_CATALOG_PATH = Path("catalogs/roadmap_completed.json")


ROADMAP_SCHEMA_PATH = Path("catalogs/schemas/roadmap.json")


ROADMAP_COMPLETED_SCHEMA_PATH = Path("catalogs/schemas/roadmap_completed.json")


CATALOG_ONBOARDING_SCHEMA_PATH = Path("catalogs/schemas/catalog_onboarding.json")


CATALOG_ENTRY_ONBOARDING_SCHEMA_PATH = Path("catalogs/schemas/catalog_entry_onboarding.json")


DEFAULT_ROADMAP_ARCHIVE_POLICY: dict[str, Any] = {
    "active_catalog_path": "catalogs/roadmap.json",
    "completed_catalog_path": "catalogs/roadmap_completed.json",
    "active_schema_path": "catalogs/schemas/roadmap.json",
    "completed_schema_path": "catalogs/schemas/roadmap_completed.json",
    "active_collection_key": "slices",
    "completed_collection_key": "completed_slices",
    "entry_id_field": "slice_id",
    "completed_status_value": "completed",
}


DEFAULT_PROTECTED_RETENTION_CLASSES: frozenset[str] = frozenset(
    {"protected_core", "long_term_foundation"}
)


VALID_LOOP_STAGES: frozenset[str] = frozenset(
    {
        "load_state",
        "project_context",
        "pre_call_gates",
        "invoke_handler",
        "adversarial_review",
        "post_call_gates",
        "gate_ratchet_review",
        "human_approval_gate",
        "commit_state",
        "emit_telemetry",
    }
)


CORE_LOOP_STAGES: frozenset[str] = frozenset(
    {
        "load_state",
        "project_context",
        "pre_call_gates",
        "invoke_handler",
        "post_call_gates",
    }
)


STAGE_PREREQUISITES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("project_context", ("load_state",)),
    ("pre_call_gates", ("project_context",)),
    ("invoke_handler", ("load_state", "project_context", "pre_call_gates")),
    ("adversarial_review", ("invoke_handler",)),
    ("post_call_gates", ("invoke_handler",)),
    ("gate_ratchet_review", ("post_call_gates",)),
    ("human_approval_gate", ("post_call_gates",)),
    ("commit_state", ("invoke_handler", "post_call_gates")),
    ("emit_telemetry", ("post_call_gates",)),
)


STAGE_ORDER_PAIRS: tuple[tuple[str, str], ...] = (
    ("adversarial_review", "post_call_gates"),
    ("gate_ratchet_review", "commit_state"),
    ("human_approval_gate", "commit_state"),
    ("commit_state", "emit_telemetry"),
)
