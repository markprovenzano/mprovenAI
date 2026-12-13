"""Dedicated entry point that reflects live catalog and architecture status into README.md.

Runs outside the main harness loop. Triggered on schedule or ahead of merge to main.
The target stays a derived summary; catalogs and docs/architecture.md remain authoritative.
File relationships are read dynamically from catalogs/file_relationships.json.
"""

from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import (
    iter_catalog_source_files,
    load_catalog_payload,
)

CATALOG = Path("catalogs/file_relationships.json")
STATUS_START_MARKER = "<!-- BEGIN_REFLECT_STATUS -->"
STATUS_END_MARKER = "<!-- END_REFLECT_STATUS -->"


def load_relationships(catalog_path: Path = CATALOG) -> list[dict[str, Any]]:
    """Load the file-relationship catalog."""
    data, err = load_catalog_payload(catalog_path)
    if err is not None or data is None:
        return []
    relationships = data.get("relationships", [])
    return relationships if isinstance(relationships, list) else []


def summarize_catalog_status(source_path: Path) -> str:
    """Build a concise status summary from a JSON catalog or architecture source file."""
    if source_path.suffix == ".json" or source_path.is_dir():
        data, err = load_catalog_payload(source_path)
        if err is None and isinstance(data, dict):
            for key, entries in data.items():
                if isinstance(entries, list):
                    active = sum(
                        1
                        for item in entries
                        if isinstance(item, dict) and item.get("status", "active") == "active"
                    )
                    planned = sum(
                        1
                        for item in entries
                        if isinstance(item, dict) and item.get("status") == "planned"
                    )
                    return (
                        f"{source_path.as_posix()} ({key}): "
                        f"{active} active, {planned} planned ({len(entries)} total)."
                    )
    return f"Authoritative architecture and catalog state documented in {source_path.as_posix()}."


def render_status_block(source_name: str, summary: str) -> str:
    """Render the marker-delimited derived status block for ``README.md``."""
    return (
        f"{STATUS_START_MARKER}\n"
        f"Derived from `{source_name}`: {summary}\n"
        f"{STATUS_END_MARKER}"
    )


def _replace_marked_status(existing_text: str, status_block: str) -> str | None:
    """Replace the marked status block inside ``existing_text`` when both markers exist."""
    start_idx = existing_text.find(STATUS_START_MARKER)
    end_idx = existing_text.find(STATUS_END_MARKER)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        return None
    after_end = end_idx + len(STATUS_END_MARKER)
    return f"{existing_text[:start_idx]}{status_block}{existing_text[after_end:]}"


def write_target(target: Path, source_name: str, summary: str) -> None:
    """Refresh the derived status block in-place or write the structured README template."""
    status_block = render_status_block(source_name, summary)
    if target.is_file():
        existing = target.read_text(encoding="utf-8")
        updated = _replace_marked_status(existing, status_block)
        if updated is not None:
            target.write_text(updated, encoding="utf-8")
            return

    content = f"""# mprovenAI

Catalog-driven, RL-capable, stateless-leaning AI OS built to place reliable multi-agent
workflows in the hands of non-technical end users while keeping system engineering governed
by deterministic zero-token gates.

## Current Status

{status_block}

## Quick Start (`.venv`)

```powershell
python -m venv .venv
.venv\\Scripts\\python.exe -m pip install -e . --group dev
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = "src"
.venv\\Scripts\\python.exe -m mprovenAI.harness.run_gates
.venv\\Scripts\\coverage.exe run -m unittest discover -s tests -v
.venv\\Scripts\\coverage.exe report -m --fail-under=80
.venv\\Scripts\\pre-commit.exe run --all-files
```

## Where Everything Lives

- `src/mprovenAI/` — core package (`harness/` adaptive loop and gates, pure `projection/`).
- `adapters/` — isolated transport, secret-store, and telemetry contracts outside core.
- `catalogs/` & `catalogs/schemas/` — strict Draft 2020-12 JSON catalogs (skills, models, routers,
  harnesses, gates, and modular roadmap).
- `docs/architecture.md` — enduring architecture specification.
- `GLOSSARY.md` — authoritative repository domain language.
- `HANDOFF.md` — compact cold-start handoff for fresh stateless sessions.
- `AGENTS.md` — workspace rules and balanced skill-scoping contract.
- `catalogs/roadmap.json` & GitHub Issues — modular roadmap source of truth (`PLAN.md` is retired).
"""
    target.write_text(content, encoding="utf-8")


def apply_reflection(source: str, target: str, action: str) -> bool:
    """Apply a catalog action. Source and target come from catalogs/file_relationships.json."""
    if action != "reflect_status":
        return False
    source_path = Path(source)
    if not source_path.exists() and not iter_catalog_source_files(source_path):
        raise SystemExit(f"{source} not found")
    summary = summarize_catalog_status(source_path)
    write_target(Path(target), source, summary)
    print(f"Wrote {target}: {summary}")
    return True


def main() -> None:
    """Reflect status across all relationships registered in catalogs/file_relationships.json."""
    relationships = load_relationships()
    applied = 0
    for rel in relationships:
        source = str(rel.get("source", ""))
        action = str(rel.get("action", ""))
        for target in rel.get("targets", []):
            if apply_reflection(source, str(target), action):
                applied += 1
    if applied == 0:
        print("No reflection targets applied from catalog.")


if __name__ == "__main__":
    main()
