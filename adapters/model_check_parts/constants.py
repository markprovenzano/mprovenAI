"""Catalog paths, output bounds, and default role instructions for model checks."""

from __future__ import annotations

from pathlib import Path

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")
DEFAULT_ROUTERS_CATALOG_PATH = Path("catalogs/routers.json")
DEFAULT_SECRETS_CATALOG_PATH = Path("catalogs/secrets.json")
DEFAULT_HARNESSES_CATALOG_PATH = Path("catalogs/harnesses.json")
MAX_MODEL_CHECK_OUTPUT_CHARS = 20_000

DEFAULT_ROLE_SYSTEM_INSTRUCTIONS: dict[str, str] = {
    "drafter": (
        "Produce a clear, concise, positively framed draft strictly grounded in the supplied input."
    ),
    "mismatch_checker": (
        "Compare the supplied draft against the requirements and input text; report concrete "
        "mismatches, omissions, or confirmation clearly and concisely."
    ),
}
