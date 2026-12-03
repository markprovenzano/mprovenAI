"""Shared entry point for running deterministic gates.

Used by local runs and by GitHub Actions so the same checks run in both places.
"""

import re
import sys
from pathlib import Path

from harness.gates import negative_framing_detector, stateful_drift_detector
from harness.harness import run_step

SOURCE_FILES = [
    Path("PLAN.md"),
    Path("GLOSSARY.md"),
] + list(Path("skills/core").glob("*.md"))

HARNESS_FILES = [
    Path("harness/reflect_readme.py"),
    Path("harness/run_gates.py"),
    Path("harness/harness.py"),
]

# Patterns that indicate a hardcoded dummy or a fixed milestone assumption.
# Built as fragments so this file does not contain the literal phrases it searches for.
DUMMY_FRAGMENTS = [
    r"sample_delta\s*=",
    r"handoff_summary\"\s*,\s*\"sample\"",
    r"Milestone\s+0\s+in\s+progress",
]


def handoff_presence_gate(delta: dict) -> bool:
    """Return True if the delta contains a non-empty handoff_summary."""
    summary = delta.get("handoff_summary", "")
    return bool(summary and str(summary).strip())


def anti_hardcoding_gate(paths: list[Path]) -> list[str]:
    """Flag hardcoded dummy deltas or fixed milestone assumptions in harness files."""
    hits = []
    for path in paths:
        if not path.exists():
            continue
        text = path.read_text()
        for frag in DUMMY_FRAGMENTS:
            if re.search(frag, text):
                hits.append(f"{path}: matched pattern")
    return hits


def main() -> int:
    """Run detectors on source-of-truth files and real deltas. Return 0 on pass, 1 on hit."""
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

    # Run a real step and check the produced delta.
    result = run_step()
    delta = result.get("delta", {})
    if handoff_presence_gate(delta):
        print("PASS handoff_presence_gate (real delta)")
    else:
        print(f"HIT handoff_presence_gate: delta={delta}")
        hits_found = True

    # Reject an empty handoff.
    empty_delta = {"handoff_summary": ""}
    if handoff_presence_gate(empty_delta):
        print("HIT handoff_presence_gate: empty summary accepted")
        hits_found = True
    else:
        print("PASS handoff_presence_gate (rejects empty)")

    # Anti-hardcoding.
    hardcode_hits = anti_hardcoding_gate(HARNESS_FILES)
    if hardcode_hits:
        print(f"HIT anti_hardcoding_gate: {hardcode_hits}")
        hits_found = True
    else:
        print("PASS anti_hardcoding_gate")

    return 1 if hits_found else 0


if __name__ == "__main__":
    sys.exit(main())
