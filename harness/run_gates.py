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
    return 1 if hits_found else 0


if __name__ == "__main__":
    sys.exit(main())
