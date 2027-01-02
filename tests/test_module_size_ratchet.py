"""Unit tests for the unconditional max_file_lines cap inside complexity_cap."""

from __future__ import annotations

import inspect
import json
import re
import tempfile
import unittest
from pathlib import Path

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import module_size_cap_check


def _write_lines(path: Path, line_count: int) -> None:
    path.write_text("value = 1\n" * line_count, encoding="utf-8")


class TestModuleSizeRatchet(unittest.TestCase):
    """Verify modules pass at the cap and fail above it with zero recorded exceptions."""

    def test_signature_omits_grandfather_fallback(self) -> None:
        """The size check exposes max_lines only, with zero grandfather parameters."""
        params = inspect.signature(module_size_cap_check).parameters
        self.assertNotIn("grandfathered_caps", params)
        self.assertIn("max_lines", params)

    def test_file_within_max_lines_passes(self) -> None:
        """A module at or under the 1,000-line God-file backstop passes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "small.py"
            _write_lines(target, 1000)
            self.assertEqual(module_size_cap_check([target], 1000, base_dir=root), [])
            self.assertEqual(module_size_cap_check([target], base_dir=root), [])

    def test_file_above_max_lines_fails_unconditionally(self) -> None:
        """A module above 1,000 lines fails with zero exception map to consult."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "wide.py"
            _write_lines(target, 1001)
            findings = module_size_cap_check([target], 1000, base_dir=root)
            self.assertEqual(len(findings), 1)
            self.assertIn("exceeds max_file_lines 1000", findings[0])
            self.assertNotIn("grandfathered", findings[0])

    def test_default_max_lines_reads_catalog_policy(self) -> None:
        """Omitting max_lines reads complexity_cap.max_file_lines from catalogs/gates.json."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gates_dir = root / "catalogs"
            gates_dir.mkdir(parents=True)
            (gates_dir / "gates.json").write_text(
                json.dumps({"gates": [{"check_id": "complexity_cap", "max_file_lines": 50}]}),
                encoding="utf-8",
            )
            target = root / "over_catalog_cap.py"
            _write_lines(target, 51)
            findings = module_size_cap_check([target], base_dir=root)
            self.assertEqual(len(findings), 1)
            self.assertIn("exceeds max_file_lines 50", findings[0])

    def test_live_complexity_cap_omits_grandfather_keys(self) -> None:
        """Live complexity_cap enforces the 1,000-line backstop with grandfather keys absent."""
        gates_data, err = load_catalog_payload(Path("catalogs/gates.json"))
        self.assertIsNone(err)
        assert gates_data is not None
        complexity = next(
            gate for gate in gates_data["gates"] if gate.get("check_id") == "complexity_cap"
        )
        self.assertEqual(complexity.get("max_file_lines"), 1000)
        self.assertNotIn("grandfathered_line_caps", complexity)
        schema = json.loads(Path("catalogs/schemas/gates.json").read_text(encoding="utf-8"))
        properties = schema["properties"]["gates"]["items"]["properties"]
        self.assertNotIn("grandfathered_line_caps", properties)
        self.assertNotIn("grandfathered_catalog_line_caps", properties)

    def test_zero_duplicate_hardcoded_module_line_caps_in_tests(self) -> None:
        """Tests delegate production module line limits to complexity_cap without magic caps."""
        stale_re = re.compile(
            r"assertLess(?:Equal)?\((?:(?!\bassert|\bdef\b).){0,240}?"
            r"splitlines\(\)[\s)]*,\s*(?:400|380|350|340|300|260|250|200)\b",
            re.DOTALL,
        )
        offenders: list[str] = []
        for test_file in sorted(Path("tests").glob("test_*.py")):
            if test_file.name == Path(__file__).name:
                continue
            if stale_re.search(test_file.read_text(encoding="utf-8")):
                offenders.append(test_file.as_posix())
        self.assertEqual(offenders, [], f"duplicate hardcoded module line-cap tests: {offenders}")
