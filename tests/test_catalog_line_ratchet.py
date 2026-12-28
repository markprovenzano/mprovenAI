"""Unit tests for unconditional catalog line caps on onboarding retention."""

from __future__ import annotations

import inspect
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companion_synth import synthesize_model_onboarding_profile
from adapters.ingest_parts.companions import _dump_compact_json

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
    """Verify catalogs pass at the recommended cap and fail above it unconditionally."""

    def test_signature_omits_grandfather_fallback(self) -> None:
        """The catalog line check has zero grandfather parameters."""
        params = inspect.signature(catalog_line_cap_check).parameters
        self.assertNotIn("grandfathered_caps", params)

    def test_catalog_within_recommended_lines_passes(self) -> None:
        """A catalog at or under max_recommended_lines passes."""
        root = _workspace(
            self,
            [_registry_entry("demo.json", 4)],
            {"demo.json": "one\ntwo\n"},
        )
        self.assertEqual(catalog_line_cap_check(root), [])

    def test_oversized_catalog_fails_with_split_note(self) -> None:
        """A catalog above its recommended line count fails even when a split note is present."""
        root = _workspace(
            self,
            [_registry_entry("wide.json", 2, note="Split this catalog by domain when it grows.")],
            {"wide.json": "one\ntwo\nthree\nfour\n"},
        )
        findings = catalog_line_cap_check(root)
        self.assertEqual(len(findings), 1)
        self.assertIn("wide.json: 4 lines exceeds max_recommended_lines 2", findings[0])
        self.assertNotIn("grandfathered", findings[0])

    def test_live_catalog_line_caps_apply_unconditionally(self) -> None:
        """Live retention gate omits grandfather keys and every shard sits within its cap."""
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
        self.assertNotIn("grandfathered_catalog_line_caps", retention_gate)
        self.assertEqual(catalog_line_cap_check(Path(".")), [])

        report = audit_catalog_hygiene(Path("."))
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["oversized_catalogs"], [])

    def test_onboarding_profiles_bound_covers_compact_warehouse_companions(self) -> None:
        """Compact warehouse companion writes stay inside the live onboarding_profiles cap."""
        meta, meta_err = load_catalog_payload(Path("catalogs/meta.json"))
        self.assertIsNone(meta_err)
        assert meta is not None
        registry = {
            str(item.get("catalog_file")): item
            for item in meta.get("catalog_registry", [])
            if isinstance(item, dict)
        }
        curation = registry["onboarding_profiles.json"]["curation_policy"]
        max_lines = int(curation["max_recommended_lines"])
        profiles_doc, profiles_err = load_catalog_payload(Path("catalogs/onboarding_profiles.json"))
        self.assertIsNone(profiles_err)
        assert profiles_doc is not None
        extras = [
            synthesize_model_onboarding_profile(
                {
                    "model_id": f"synth_warehouse_companion_{idx}",
                    "provider": "synth_cloud",
                    "adapter_type": "openai_compatible",
                    "endpoint_url": "https://example.invalid/v1",
                    "upstream_model": f"synth-warehouse-{idx}",
                    "secret_ref": "secret://local_env/workspace/synth_api_key",
                    "privacy_tier": "cloud_zero_retention",
                }
            )
            for idx in range(3)
        ]
        rewritten = {
            **profiles_doc,
            "profiles": [*list(profiles_doc.get("profiles") or ()), *extras],
        }
        compact_lines = len((_dump_compact_json(rewritten) + "\n").splitlines())
        self.assertLessEqual(compact_lines, max_lines)
        self.assertEqual(catalog_line_cap_check(Path(".")), [])
