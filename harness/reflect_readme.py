"""Dedicated entry point that reflects PLAN.md milestone status into README.md.

Runs outside the main 6-step loop. Triggered on schedule or before merge to main.
README.md stays a derived summary; PLAN.md remains the single source of truth.
Milestone names are read from PLAN.md; none are hardcoded.
File relationships are read from catalogs/file_relationships.yaml.
"""

import re
from pathlib import Path

import yaml  # type: ignore[import-untyped]

CATALOG = Path("catalogs/file_relationships.yaml")
PLAN = Path("PLAN.md")
README = Path("README.md")


def load_relationships() -> list[dict]:
    """Load the file-relationship catalog."""
    if not CATALOG.exists():
        return []
    data = yaml.safe_load(CATALOG.read_text()) or {}
    return data.get("relationships", [])


def extract_current_status(plan_text: str) -> str:
    """Pull a short summary of the first incomplete milestone from PLAN.md."""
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
        return "Plan status available in PLAN.md."
    return f"{current_milestone}: {completed} items complete, {open_items} open."


def write_readme(summary: str) -> None:
    """Write a concise README that points back to PLAN.md."""
    content = f"""# mprovenAI

Stateless multi-agent system for non-technical users.

Current status (derived from PLAN.md): {summary}

See PLAN.md for the full plan, milestones, and source of truth.
"""
    README.write_text(content)


def main() -> None:
    if not PLAN.exists():
        raise SystemExit("PLAN.md not found")
    relationships = load_relationships()
    # Use the catalog to decide whether README is a target of PLAN.md.
    plan_rel = next((r for r in relationships if r.get("source") == "PLAN.md"), None)
    if plan_rel and "README.md" in plan_rel.get("targets", []):
        plan_text = PLAN.read_text()
        summary = extract_current_status(plan_text)
        write_readme(summary)
        print(f"Wrote README.md: {summary}")
    else:
        print("No README reflection target found in catalog.")


if __name__ == "__main__":
    main()
