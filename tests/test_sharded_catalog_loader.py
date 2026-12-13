"""Synthetic unit tests for the generic folder-capable JSON catalog loader."""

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
    load_roadmap_slices,
)
from mprovenAI.harness.catalog_hygiene_checks.curation import catalog_line_cap_check
from mprovenAI.harness.catalog_hygiene_checks.shard_loader import discover_catalog_paths
from mprovenAI.harness.loop.profiles import load_harnesses_catalog
from mprovenAI.harness.policy.loaders import load_runtime_gates
from mprovenAI.harness.routing import load_models_catalog, load_routers_catalog
from mprovenAI.harness.run_gates import (
    check_catalog_integrity,
    load_agnostic_contracts,
    load_gates_catalog,
    resolve_scope_paths,
)
from mprovenAI.harness.skills import load_skills_catalog_with_errors


def _write_json(path: Path, payload: Any) -> Path:
    """Write formatted UTF-8 JSON to ``path``, creating parent folders automatically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _minimal_schema(collection_key: str, id_field: str) -> dict[str, Any]:
    """Build a strict Draft 2020-12 catalog schema for synthetic sharded tests."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": [collection_key],
        "properties": {
            collection_key: {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [id_field, "label"],
                    "properties": {
                        id_field: {"type": "string", "minLength": 1},
                        "label": {"type": "string", "minLength": 1},
                    },
                },
            }
        },
    }


def _registry_entry(
    catalog_file: str,
    collection_key: str,
    id_field: str,
    *,
    max_lines: int = 40,
) -> dict[str, Any]:
    """Build a synthetic catalog_registry entry for meta.json."""
    stem = Path(catalog_file).stem
    return {
        "catalog_file": catalog_file,
        "schema_path": f"catalogs/schemas/{stem}.json",
        "collection_key": collection_key,
        "entry_id_field": id_field,
        "retention_class": "long_term_foundation",
        "allow_retirement": False,
        "onboarding_status": "active",
        "curation_policy": {
            "max_recommended_lines": max_lines,
            "max_recommended_entries": 20,
            "split_strategy": "split_by_domain_category",
            "overlap_watch_targets": [],
            "split_plan_note": "Partition entries cleanly by domain shard.",
        },
        "entry_onboarding_requirements": {
            "require_schema_validation": True,
            "require_unique_id": True,
            "require_positive_framing": True,
            "require_secret_scan": True,
            "required_fields": [id_field],
            "cross_catalog_checks": [],
        },
        "description": f"Synthetic catalog entry for {catalog_file}.",
    }


class TestShardedCatalogLoader(unittest.TestCase):
    """Verify single-file parity, deterministic shard merging, and fail-closed checks."""

    def _tmp_root(self) -> Path:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name)

    def test_single_file_loading_and_source_enumeration(self) -> None:
        """A single .json catalog file loads cleanly and enumerates itself."""
        root = self._tmp_root()
        single = _write_json(
            root / "catalogs" / "widgets.json",
            {"widgets": [{"widget_id": "w1", "label": "Alpha"}]},
        )
        data, err = load_catalog_payload(single)
        self.assertIsNone(err)
        self.assertEqual(data, {"widgets": [{"widget_id": "w1", "label": "Alpha"}]})
        self.assertEqual(iter_catalog_source_files(single), [single])

    def test_multi_shard_folder_merges_deterministically_by_sorted_filename(self) -> None:
        """Shards merge in sorted filename order via directory path or absent .json stem path."""
        root = self._tmp_root()
        shard_dir = root / "catalogs" / "widgets"
        # Write shards out of lexicographical order to verify deterministic sorting.
        s2 = _write_json(
            shard_dir / "02_beta.json",
            {"policy_version": "1.0", "widgets": [{"widget_id": "w2", "label": "Beta"}]},
        )
        s1 = _write_json(
            shard_dir / "01_alpha.json",
            {"policy_version": "1.0", "widgets": [{"widget_id": "w1", "label": "Alpha"}]},
        )
        s3 = _write_json(
            shard_dir / "03_gamma.json",
            {"widgets": [{"widget_id": "w3", "label": "Gamma"}]},
        )

        # Direct directory path and absent sibling .json path yield identical merged payloads.
        dir_data, dir_err = load_catalog_payload(shard_dir)
        json_alias = root / "catalogs" / "widgets.json"
        alias_data, alias_err = load_catalog_payload(json_alias)

        self.assertIsNone(dir_err)
        self.assertIsNone(alias_err)
        expected = {
            "policy_version": "1.0",
            "widgets": [
                {"widget_id": "w1", "label": "Alpha"},
                {"widget_id": "w2", "label": "Beta"},
                {"widget_id": "w3", "label": "Gamma"},
            ],
        }
        self.assertEqual(dir_data, expected)
        self.assertEqual(alias_data, expected)
        self.assertEqual(iter_catalog_source_files(json_alias), [s1, s2, s3])
        self.assertEqual(discover_catalog_paths(root / "catalogs"), [("widgets.json", shard_dir)])

    def test_duplicate_id_across_shards_fails_closed(self) -> None:
        """Duplicate entity IDs across shards are rejected using registry, schema, or inference."""
        root = self._tmp_root()
        shard_dir = root / "catalogs" / "widgets"
        _write_json(shard_dir / "01_first.json", {"widgets": [{"widget_id": "dup-1"}]})
        _write_json(shard_dir / "02_second.json", {"widgets": [{"widget_id": "dup-1"}]})

        data, err = load_catalog_payload(shard_dir)
        self.assertIsNone(data)
        self.assertIsNotNone(err)
        self.assertIn("duplicate widget_id 'dup-1'", err or "")
        self.assertIn("01_first.json", err or "")

        # Verify custom entry_id_field derivation from meta.json works identically.
        meta_root = self._tmp_root()
        _write_json(
            meta_root / "catalogs" / "meta.json",
            {"catalog_registry": [_registry_entry("links.json", "links", "source")]},
        )
        links_dir = meta_root / "catalogs" / "links"
        _write_json(links_dir / "01_a.json", {"links": [{"source": "README.md"}]})
        _write_json(links_dir / "02_b.json", {"links": [{"source": "README.md"}]})
        meta_data, meta_err = load_catalog_payload(meta_root / "catalogs" / "links.json")
        self.assertIsNone(meta_data)
        self.assertIn("duplicate source 'README.md'", meta_err or "")

        # Verify schema-derived ID detection when meta.json is absent.
        schema_root = self._tmp_root()
        _write_json(
            schema_root / "catalogs" / "schemas" / "items.json",
            _minimal_schema("items", "item_id"),
        )
        items_dir = schema_root / "catalogs" / "items"
        _write_json(items_dir / "a.json", {"items": [{"item_id": "k1", "label": "One"}]})
        _write_json(items_dir / "b.json", {"items": [{"item_id": "k1", "label": "Two"}]})
        schema_data, schema_err = load_catalog_payload(items_dir)
        self.assertIsNone(schema_data)
        self.assertIn("duplicate item_id 'k1'", schema_err or "")

    def test_conflicting_collection_key_and_metadata_fail_closed(self) -> None:
        """Mismatched top-level collection keys or conflicting metadata values fail closed."""
        root = self._tmp_root()
        mismatch_dir = root / "catalogs" / "mismatch"
        _write_json(mismatch_dir / "01_a.json", {"gates": [{"check_id": "g1"}]})
        _write_json(mismatch_dir / "02_b.json", {"tools": [{"tool_id": "t1"}]})
        data, err = load_catalog_payload(mismatch_dir)
        self.assertIsNone(data)
        self.assertIn("missing required collection array 'gates'", err or "")

        conflict_dir = root / "catalogs" / "conflict"
        _write_json(conflict_dir / "01_a.json", {"version": "1.0", "items": [{"id": "a"}]})
        _write_json(conflict_dir / "02_b.json", {"version": "2.0", "items": [{"id": "b"}]})
        cdata, cerr = load_catalog_payload(conflict_dir)
        self.assertIsNone(cdata)
        self.assertIn("conflicting top-level metadata key 'version'", cerr or "")

        # Distinct JSON types (bool vs int) also register as a metadata conflict.
        type_dir = root / "catalogs" / "type_conflict"
        _write_json(type_dir / "01_a.json", {"flag": True, "items": [{"id": "a"}]})
        _write_json(type_dir / "02_b.json", {"flag": 1, "items": [{"id": "b"}]})
        tdata, terr = load_catalog_payload(type_dir)
        self.assertIsNone(tdata)
        self.assertIn("conflicting top-level metadata key 'flag'", terr or "")

    def test_empty_missing_and_malformed_folders_fail_closed(self) -> None:
        """Empty directories, absent paths, and malformed shard files fail closed."""
        root = self._tmp_root()
        empty_dir = root / "catalogs" / "empty_cat"
        empty_dir.mkdir(parents=True)
        edata, eerr = load_catalog_payload(empty_dir)
        self.assertIsNone(edata)
        self.assertIn("catalog shard directory empty", eerr or "")
        self.assertEqual(iter_catalog_source_files(empty_dir), [])

        missing = root / "catalogs" / "absent.json"
        mdata, merr = load_catalog_payload(missing)
        self.assertIsNone(mdata)
        self.assertIn("catalog file missing", merr or "")
        self.assertEqual(iter_catalog_source_files(missing), [])

        bad_dir = root / "catalogs" / "broken"
        bad_dir.mkdir(parents=True)
        (bad_dir / "01_bad.json").write_text("{not valid json", encoding="utf-8")
        bdata, berr = load_catalog_payload(bad_dir)
        self.assertIsNone(bdata)
        self.assertIn("malformed JSON", berr or "")

        list_root_dir = root / "catalogs" / "list_root"
        _write_json(list_root_dir / "01_list.json", [1, 2, 3])
        ldata, lerr = load_catalog_payload(list_root_dir)
        self.assertIsNone(ldata)
        self.assertIn("expected JSON object at root", lerr or "")

    def test_per_shard_line_cap_hygiene_integrity_and_scope_scanning(self) -> None:
        """Line-cap ratchet, integrity, hygiene audit, and scope expansion work per shard."""
        root = self._tmp_root()
        catalogs_dir = root / "catalogs"
        _write_json(
            catalogs_dir / "schemas" / "widgets.json",
            _minimal_schema("widgets", "widget_id"),
        )
        _write_json(
            catalogs_dir / "meta.json",
            {
                "protected_retention_classes": ["protected_core", "long_term_foundation"],
                "catalog_registry": [
                    _registry_entry("widgets.json", "widgets", "widget_id", max_lines=10)
                ],
            },
        )
        shard1 = _write_json(
            catalogs_dir / "widgets" / "01_core.json",
            {"widgets": [{"widget_id": "w1", "label": "Core"}]},
        )
        shard2 = _write_json(
            catalogs_dir / "widgets" / "02_extra.json",
            {"widgets": [{"widget_id": "w2", "label": "Extra"}]},
        )

        # Each shard is 8 lines (<= 10) even though combined lines are 16 (> 10).
        self.assertEqual(catalog_line_cap_check(root, None), [])

        # A grandfathered entry on a now-compliant sharded catalog prompts tightening removal.
        tighten = catalog_line_cap_check(root, {"widgets.json": 50})
        self.assertEqual(len(tighten), 1)
        self.assertIn("within max_recommended_lines 10", tighten[0])

        # Schema integrity check discovers the sharded folder and validates the merged payload.
        self.assertFalse(
            check_catalog_integrity(
                catalogs_dir=catalogs_dir,
                schema_map={"widgets.json": "catalogs/schemas/widgets.json"},
                base_dir=root,
            )
        )

        # Scope expansion resolves literal .json aliases and catalogs/*.json to per-shard files.
        self.assertEqual(
            resolve_scope_paths(["catalogs/widgets.json"], base_dir=root),
            [shard1, shard2],
        )
        glob_resolved = resolve_scope_paths(["catalogs/*.json"], base_dir=root)
        self.assertIn(shard1, glob_resolved)
        self.assertIn(shard2, glob_resolved)

        # Exceeding max_recommended_lines on one shard surfaces that exact shard path.
        _write_json(
            shard2,
            {
                "widgets": [
                    {"widget_id": "w2", "label": "Extra"},
                    {"widget_id": "w3", "label": "Expanded"},
                ]
            },
        )
        overage = catalog_line_cap_check(root, None)
        self.assertEqual(len(overage), 1)
        self.assertIn("widgets/02_extra.json", overage[0])
        self.assertIn("exceeds max_recommended_lines 10", overage[0])

        # Hygiene audit flags an unregistered shard directory under catalogs/.
        _write_json(catalogs_dir / "stray" / "01.json", {"stray": [{"id": "s1"}]})
        report = audit_catalog_hygiene(
            root,
            meta_path=catalogs_dir / "meta.json",
            gates_path=root / "missing_gates.json",
        )
        self.assertTrue(
            any(
                "unregistered catalog file" in err and "stray.json" in err
                for err in report["errors"]
            ),
            report["errors"],
        )

    def test_core_harness_readers_load_sharded_domain_folders_identically(self) -> None:
        """Gates, tools, models, routers, skills, harnesses, and roadmap load from shard folders."""
        root = self._tmp_root()
        cat = root / "catalogs"

        # Sharded gates catalog
        _write_json(
            cat / "gates" / "01_core.json",
            {
                "gates": [
                    {
                        "check_id": "gate_a",
                        "gate_type": "regex_exclusion",
                        "execution_phase": "pre_call",
                        "status": "active",
                        "applies_to_harnesses": ["all"],
                    }
                ]
            },
        )
        _write_json(
            cat / "gates" / "02_extra.json",
            {
                "gates": [
                    {
                        "check_id": "gate_b",
                        "gate_type": "python_check",
                        "execution_phase": "pre_call",
                        "status": "active",
                        "applies_to_harnesses": ["dev"],
                    }
                ]
            },
        )
        gates, gate_errs = load_gates_catalog(cat / "gates.json")
        self.assertEqual(gate_errs, [])
        self.assertEqual([g["check_id"] for g in gates], ["gate_a", "gate_b"])
        rt_gates, rt_errs = load_runtime_gates(
            cat / "gates.json", execution_phase="pre_call", harness_id="dev"
        )
        self.assertEqual(rt_errs, [])
        self.assertEqual([g["check_id"] for g in rt_gates], ["gate_a", "gate_b"])

        # Sharded tools catalog
        _write_json(
            cat / "tools" / "01_lint.json", {"tools": [{"tool_id": "ruff", "category": "lint"}]}
        )
        _write_json(
            cat / "tools" / "02_type.json", {"tools": [{"tool_id": "mypy", "category": "type"}]}
        )
        contracts = load_agnostic_contracts(cat / "tools.json")
        self.assertEqual(contracts, {"lint": {"ruff"}, "type": {"mypy"}})

        # Sharded models & routers catalogs
        _write_json(cat / "models" / "01_local.json", {"models": [{"model_id": "m_local"}]})
        _write_json(cat / "models" / "02_cloud.json", {"models": [{"model_id": "m_cloud"}]})
        models, m_errs = load_models_catalog(cat / "models.json")
        self.assertEqual(m_errs, [])
        self.assertEqual([m["model_id"] for m in models], ["m_local", "m_cloud"])

        _write_json(cat / "routers" / "01_det.json", {"routers": [{"router_id": "r_det"}]})
        _write_json(cat / "routers" / "02_bandit.json", {"routers": [{"router_id": "r_bandit"}]})
        routers, r_errs = load_routers_catalog(cat / "routers.json")
        self.assertEqual(r_errs, [])
        self.assertEqual([r["router_id"] for r in routers], ["r_det", "r_bandit"])

        # Sharded skills catalog
        _write_json(
            cat / "skills" / "01_core.json",
            {
                "skills": [
                    {
                        "skill_id": "core-one",
                        "file_path": None,
                        "is_core": True,
                        "purpose": "Keep outputs concise.",
                        "exit_condition": "Output validates cleanly.",
                        "status": "active",
                    }
                ]
            },
        )
        _write_json(
            cat / "skills" / "02_step.json",
            {
                "skills": [
                    {
                        "skill_id": "step-two",
                        "file_path": None,
                        "is_core": False,
                        "purpose": "Execute step two.",
                        "exit_condition": "Step two validates cleanly.",
                        "steps": ["step_two"],
                        "status": "active",
                    }
                ]
            },
        )
        skills, s_errs = load_skills_catalog_with_errors(cat / "skills.json")
        self.assertEqual(s_errs, [])
        self.assertEqual([s["skill_id"] for s in skills], ["core-one", "step-two"])

        # Sharded harnesses catalog
        _write_json(
            cat / "harnesses" / "01_dev.json",
            {
                "harnesses": [
                    {
                        "harness_id": "dev",
                        "harness_type": "dev",
                        "max_iterations": 10,
                        "loop_detection_threshold": 3,
                        "max_wall_clock_seconds": 300,
                        "human_approval_gate": False,
                        "stop_conditions": ["done"],
                        "filesystem_mount": "workspace_rw",
                        "default_loop_topology_id": "deterministic_six_step",
                        "status": "active",
                    }
                ]
            },
        )
        profiles, h_errs = load_harnesses_catalog(cat / "harnesses.json")
        self.assertEqual(h_errs, [])
        self.assertEqual([p["harness_id"] for p in profiles], ["dev"])

        # Sharded roadmap & completed roadmap catalogs
        _write_json(cat / "roadmap" / "01_a.json", {"slices": [{"slice_id": "s-one"}]})
        _write_json(cat / "roadmap" / "02_b.json", {"slices": [{"slice_id": "s-two"}]})
        _write_json(
            cat / "roadmap_completed" / "01_done.json",
            {"completed_slices": [{"slice_id": "s-zero"}]},
        )
        active_slices, completed_slices, rm_errs = load_roadmap_slices(root)
        self.assertEqual(rm_errs, [])
        self.assertEqual([s["slice_id"] for s in active_slices], ["s-one", "s-two"])
        self.assertEqual([s["slice_id"] for s in completed_slices], ["s-zero"])


if __name__ == "__main__":
    unittest.main()
