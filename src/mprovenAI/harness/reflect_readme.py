"""Dedicated entry point that reflects live catalog and architecture status into README.md.

Runs outside the main harness loop. Triggered on schedule or ahead of merge to main.
The target stays a derived summary; catalogs and docs/architecture.md remain authoritative.
File relationships are read dynamically from catalogs/file_relationships.json.
"""

import json
from pathlib import Path
from typing import Any

CATALOG = Path("catalogs/file_relationships.json")


def load_relationships(catalog_path: Path = CATALOG) -> list[dict[str, Any]]:
    """Load the file-relationship catalog."""
    if not catalog_path.exists():
        return []
    data = json.loads(catalog_path.read_text(encoding="utf-8")) or {}
    relationships = data.get("relationships", [])
    return relationships if isinstance(relationships, list) else []


def summarize_catalog_status(source_path: Path) -> str:
    """Build a concise status summary from a JSON catalog or architecture source file."""
    if source_path.suffix == ".json":
        data = json.loads(source_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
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


def write_target(target: Path, source_name: str, summary: str) -> None:
    """Write a concise, accessible README derived from the authoritative source."""
    content = f"""# mprovenAI

Stateless multi-agent system designed for both non-technical users and AI development harnesses.

## Current Status

Derived from `{source_name}`: {summary}

## Quick Start

```bash
PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates
PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v
pre-commit run --all-files
```

## Where Everything Lives

- `src/mprovenAI/` — core package (`harness/` loop and gates, `projection/` context slicing).
- `catalogs/` & `catalogs/schemas/` — strict Draft 2020-12 JSON catalogs for all capabilities.
- `docs/architecture.md` & `docs/adr/` — system architecture and Architecture Decision Records.
- `GLOSSARY.md` — authoritative repository domain language.
- `HANDOFF.md` — compact cold-start handoff for fresh sessions.
- GitHub Issues — active roadmap and work backlog (`PLAN.md` is retired to a concise pointer).
"""
    target.write_text(content, encoding="utf-8")


def apply_reflection(source: str, target: str, action: str) -> bool:
    """Apply a catalog action. Source and target come from catalogs/file_relationships.json."""
    if action != "reflect_status":
        return False
    source_path = Path(source)
    if not source_path.exists():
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
