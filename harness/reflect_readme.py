"""Dedicated entry point that reflects PLAN.md milestone status into README.md.

Runs outside the main 6-step loop. Triggered on schedule or before merge to main.
README.md stays a derived summary; PLAN.md remains the single source of truth.
"""

from pathlib import Path

PLAN = Path("PLAN.md")
README = Path("README.md")


def extract_current_status(plan_text: str) -> str:
    """Pull a short summary of the current milestone from PLAN.md."""
    lines = plan_text.splitlines()
    summary_lines = []
    in_milestone_0 = False
    for line in lines:
        if line.startswith("## Milestone 0"):
            in_milestone_0 = True
            continue
        if in_milestone_0 and line.startswith("## "):
            break
        if in_milestone_0 and line.strip().startswith("- [x]"):
            summary_lines.append(line.strip())
    if not summary_lines:
        return "Milestone 0 in progress."
    completed = len(summary_lines)
    return f"Milestone 0: {completed} items complete."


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
    plan_text = PLAN.read_text()
    summary = extract_current_status(plan_text)
    write_readme(summary)
    print(f"Wrote README.md: {summary}")


if __name__ == "__main__":
    main()
