"""Dedicated entry point that reflects milestone status from a source file into a target.

Runs outside the main 6-step loop. Triggered on schedule or before merge to main.
The target stays a derived summary; the source remains the single source of truth.
Milestone names are read from the source; none are hardcoded.
File relationships are read from catalogs/file_relationships.json.
"""

import json
import re
from pathlib import Path

CATALOG = Path("catalogs/file_relationships.json")


def load_relationships() -> list[dict]:
    """Load the file-relationship catalog."""
    if not CATALOG.exists():
        return []
    data = json.loads(CATALOG.read_text(encoding="utf-8")) or {}
    return data.get("relationships", [])


def extract_current_status(plan_text: str) -> str:
    """Pull a short summary of the first incomplete milestone from the source."""
    lines = plan_text.splitlines()
    current_milestone = None
    completed = 0
    open_items = 0
    for line in lines:
        m = re.match(r"^## (Milestone .+)$", line)
        if m:
            if current_milestone is None or open_items == 0:
                current_milestone = m.group(1)
                completed = 0
                open_items = 0
            continue
        if current_milestone and line.strip().startswith("- [x]"):
            completed += 1
        elif current_milestone and line.strip().startswith("- [ ]"):
            open_items += 1
        if current_milestone and line.startswith("## ") and not line.startswith("## Milestone"):
            break
    if current_milestone is None:
        return "Plan status available in the source file."
    return f"{current_milestone}: {completed} items complete, {open_items} open."


def write_target(target: Path, source_name: str, summary: str) -> None:
    """Write a concise target that points back to the source."""
    content = f"""# mprovenAI

Stateless multi-agent system for non-technical users.

Current status (derived from {source_name}): {summary}

See {source_name} for the full plan, milestones, and source of truth.
"""
    target.write_text(content, encoding="utf-8")


def apply_reflection(source: str, target: str, action: str) -> bool:
    """Apply a catalog action. Source and target come from the catalog."""
    if action != "reflect_status":
        return False
    source_path = Path(source)
    if not source_path.exists():
        raise SystemExit(f"{source} not found")
    summary = extract_current_status(source_path.read_text(encoding="utf-8"))
    write_target(Path(target), source, summary)
    print(f"Wrote {target}: {summary}")
    return True


def main() -> None:
    relationships = load_relationships()
    applied = 0
    for rel in relationships:
        source = rel.get("source", "")
        action = rel.get("action", "")
        for target in rel.get("targets", []):
            if apply_reflection(source, target, action):
                applied += 1
    if applied == 0:
        print("No reflection targets applied from catalog.")


if __name__ == "__main__":
    main()
