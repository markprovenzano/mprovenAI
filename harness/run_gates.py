"""Shared entry point for running the negative-framing detector.

Used by local runs and by GitHub Actions so the same check runs in both places.
"""

import sys
from pathlib import Path

from harness.gates import negative_framing_detector

SOURCE_FILES = [
    Path("PLAN.md"),
    Path("GLOSSARY.md"),
] + list(Path("skills/core").glob("*.md"))


def main() -> int:
    """Run the detector on source-of-truth files. Return 0 on pass, 1 on hit."""
    hits_found = False
    for path in SOURCE_FILES:
        if not path.exists():
            continue
        text = path.read_text()
        hits = negative_framing_detector(text)
        if hits:
            print(f"HIT {path}: {hits}")
            hits_found = True
        else:
            print(f"PASS {path}")
    return 1 if hits_found else 0


if __name__ == "__main__":
    sys.exit(main())
