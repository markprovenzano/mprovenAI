"""Unit tests for the catalog line-cap ratchet on onboarding retention."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import (
    audit_catalog_hygiene,
    iter_catalog_source_files,
    load_catalog_payload,
)
from mprovenAI.harness.catalog_hygiene_checks.curation import catalog_line_cap_check


def _registry_entry(
    catalog_file: str,
    max_lines: int,
    *,
    note: str | None = None,
) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "max_recommended_lines": max_lines,
        "split_strategy": "split_by_domain",
    }
    if note is not None:
        policy["split_plan_note"] = note
    return {"catalog_file": catalog_file, "curation_policy": policy}


def _workspace(
    test: unittest.TestCase,
    entries: list[dict[str, Any]],
    files: dict[str, str],
) -> Path:
    temporary = tempfile.TemporaryDirectory()
    test.addCleanup(temporary.cleanup)
    root = Path(temporary.name)
    catalogs = root / "catalogs"
    catalogs.mkdir()
    meta = {
        "protected_retention_classes": ["protected_core"],
        "catalog_registry": entries,
    }
    (catalogs / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    for name, text in files.items():
        (catalogs / name).write_text(text, encoding="utf-8")
    return root


class TestCatalogLineRatchet(unittest.TestCase):
    """Verify clean, oversized, grown, and stale catalog line-cap outcomes."""

    def test_catalog_within_recommended_lines_passes(self) -> None:
        """A catalog at or under max_recommended_lines passes with an empty cap map."""
        root = _workspace(
            self,
            [_registry_entry("demo.json", 4)],
            {"demo.json": "one\ntwo\n"},
        )
        self.assertEqual(catalog_line_cap_check(root, None), [])

    def test_ungrandfathered_oversized_catalog_fails_with_split_note(self) -> None:
        """A catalog above its recommended line count fails even when a split note is present."""
        root = _workspace(
            self,
            [_registry_entry("wide.json", 2, note="Split this catalog by domain when it grows.")],
            {"wide.json": "one\ntwo\nthree\nfour\n"},
        )
        findings = catalog_line_cap_check(root, None)
        self.assertEqual(len(findings), 1)
        self.assertIn("wide.json: 4 lines exceeds max_recommended_lines 2", findings[0])

    def test_grandfathered_catalog_that_grows_fails(self) -> None:
        """A recorded catalog fails when its line count grows by one past the cap."""
        entry = _registry_entry("wide.json", 2)
        root = _workspace(self, [entry], {"wide.json": "one\ntwo\nthree\nfour\n"})
        caps = {"wide.json": 4}
        self.assertEqual(catalog_line_cap_check(root, caps), [])
        (root / "catalogs" / "wide.json").write_text(
            "one\ntwo\nthree\nfour\nfive\n",
            encoding="utf-8",
        )
        findings = catalog_line_cap_check(root, caps)
        self.assertEqual(len(findings), 1)
        self.assertIn("exceeds grandfathered catalog cap 4", findings[0])

    def test_stale_grandfathered_catalog_fails(self) -> None:
        """An absent recorded catalog, or one now within its recommended size, asks for removal."""
        missing = _workspace(self, [], {})
        absent = catalog_line_cap_check(missing, {"gone.json": 20})
        self.assertEqual(len(absent), 1)
        self.assertIn("grandfathered catalog is absent", absent[0])
        self.assertIn("grandfathered_catalog_line_caps", absent[0])

        shrunk = _workspace(
            self,
            [_registry_entry("demo.json", 10)],
            {"demo.json": "one\ntwo\n"},
        )
        findings = catalog_line_cap_check(shrunk, {"demo.json": 30})
        self.assertEqual(len(findings), 1)
        self.assertIn("within max_recommended_lines 10", findings[0])
        self.assertIn("grandfathered_catalog_line_caps", findings[0])

    def test_live_grandfathered_catalog_line_caps_is_empty(self) -> None:
        """Live repo keeps grandfathered_catalog_line_caps empty with sharded gates and tools."""
        gates_path = Path("catalogs/gates.json")
        tools_path = Path("catalogs/tools.json")
        self.assertFalse(gates_path.exists())
        self.assertFalse(tools_path.exists())
        self.assertGreater(len(iter_catalog_source_files(gates_path)), 1)
        self.assertGreater(len(iter_catalog_source_files(tools_path)), 1)

        gates_data, err = load_catalog_payload(gates_path)
        self.assertIsNone(err)
        assert gates_data is not None
        retention_gate = next(
            gate
            for gate in gates_data["gates"]
            if gate.get("check_id") == "catalog_onboarding_and_retention_gate"
        )
        self.assertEqual(retention_gate.get("grandfathered_catalog_line_caps"), {})
        self.assertEqual(catalog_line_cap_check(Path("."), {}), [])

        report = audit_catalog_hygiene(Path("."))
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["oversized_catalogs"], [])
