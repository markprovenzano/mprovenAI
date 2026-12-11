"""Unit tests for the max_file_lines ratchet inside complexity_cap."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from mprovenAI.harness.code_checks import module_size_cap_check


def _write_lines(path: Path, line_count: int) -> None:
    path.write_text("value = 1\n" * line_count, encoding="utf-8")


class TestModuleSizeRatchet(unittest.TestCase):
    """Verify clean, oversized, grown, and stale module size outcomes."""

    def test_file_within_max_lines_passes(self) -> None:
        """A module at or under 400 lines passes with an empty grandfather map."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "small.py"
            _write_lines(target, 400)
            self.assertEqual(
                module_size_cap_check([target], 400, None, base_dir=root),
                [],
            )

    def test_ungrandfathered_file_above_max_lines_fails(self) -> None:
        """A module above 400 lines fails when it has no recorded cap."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "wide.py"
            _write_lines(target, 401)
            findings = module_size_cap_check([target], 400, None, base_dir=root)
            self.assertEqual(len(findings), 1)
            self.assertIn("exceeds max_file_lines 400", findings[0])

    def test_grandfathered_file_that_grows_fails(self) -> None:
        """A recorded module fails when its line count grows by one past the cap."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "legacy.py"
            _write_lines(target, 410)
            caps = {"legacy.py": 410}
            self.assertEqual(
                module_size_cap_check([target], 400, caps, base_dir=root),
                [],
            )
            _write_lines(target, 411)
            findings = module_size_cap_check([target], 400, caps, base_dir=root)
            self.assertEqual(len(findings), 1)
            self.assertIn("exceeds grandfathered cap 410", findings[0])

    def test_stale_grandfathered_entry_fails(self) -> None:
        """A recorded path that is absent asks for removal so the ratchet only tightens."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            findings = module_size_cap_check(
                [],
                400,
                {"retired.py": 500},
                base_dir=root,
            )
            self.assertEqual(len(findings), 1)
            self.assertIn("grandfathered path is absent", findings[0])
            self.assertIn("grandfathered_line_caps", findings[0])

    def test_grandfathered_file_now_within_max_lines_fails(self) -> None:
        """A recorded module that shrinks to 400 lines or fewer asks for cap removal."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "legacy.py"
            _write_lines(target, 400)
            findings = module_size_cap_check(
                [target],
                400,
                {"legacy.py": 500},
                base_dir=root,
            )
            self.assertEqual(len(findings), 1)
            self.assertIn("within max_file_lines 400", findings[0])
            self.assertIn("grandfathered_line_caps", findings[0])
