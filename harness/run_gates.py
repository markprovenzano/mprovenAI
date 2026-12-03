"""Shared entry point for running deterministic gates.

Used by local runs and by GitHub Actions so the same checks run in both places.
"""

import sys
from pathlib import Path

from harness.gates import negative_framing_detector, stateful_drift_detector

SOURCE_FILES = [
    Path("PLAN.md"),
    Path("GLOSSARY.md"),
] + list(Path("skills/core").glob("*.md"))


def handoff_presence_gate(delta: dict) -> bool:
    """Return True if the delta contains a non-empty handoff_summary."""
    summary = delta.get("handoff_summary", "")
    return bool(summary and summary.strip())


def main() -> int:
    """Run detectors on source-of-truth files. Return 0 on pass, 1 on hit."""
    hits_found = False
    for path in SOURCE_FILES:
        if not path.exists():
            continue
        text = path.read_text()
        framing = negative_framing_detector(text)
        drift = stateful_drift_detector(text)
        if framing or drift:
            print(f"HIT {path}: framing={framing} drift={drift}")
            hits_found = True
        else:
            print(f"PASS {path}")

    # Handoff presence is enforced on deltas produced by the main loop.
    # This entry point confirms the gate function exists and is importable.
    sample_delta = {"handoff_summary": "sample"}
    if not handoff_presence_gate(sample_delta):
        print("HIT handoff_presence_gate: sample delta failed")
        hits_found = True
    else:
        print("PASS handoff_presence_gate")

    return 1 if hits_found else 0


if __name__ == "__main__":
    sys.exit(main())
