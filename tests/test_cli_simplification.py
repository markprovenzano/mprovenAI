"""Unified CLI, ingestion contract, model-health proposals, dogfood context, and roadmap rank."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.cli import (
    build_argv,
    check_argv,
    doctor_argv,
    ingest_argv,
    run_unified_cli,
)
from adapters.dogfood_parts.loop import run_dogfood_builder_loop
from adapters.ingest_parts.cli import main as ingest_main
from adapters.ingest_parts.contract_export import render_ingestion_contract
from adapters.onboarding_parts.model_health import ModelHealthRequest, maintain_model_slots

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice

_SHA = "7fdc049fc8d458201958aa2b9b52f39553bce1c4"
_CLI_SHA = "12e865144cc4f3adf399e9d835971e7a78d07006"


class ContractExportTests(unittest.TestCase):
    def test_export_is_deterministic_and_matches_the_committed_file(self) -> None:
        first = render_ingestion_contract(Path("."))
        second = render_ingestion_contract(Path("."))
        committed = Path("docs/INGESTION_CONTRACT.md").read_text(encoding="utf-8")
        self.assertEqual(first, second)
        self.assertEqual(committed, first)
        self.assertIn("## Envelope", first)
        self.assertIn("`candidates`", first)
        self.assertIn("`planned`", first)
        self.assertIn("local_ollama_qwen3_8_27b", first)
        self.assertIn("`never`", first)

    def test_cli_writes_the_same_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "contract.md"
            code = ingest_main(["--export-contract", "--workspace", ".", "--output", str(dest)])
            self.assertEqual(code, 0)
            self.assertEqual(dest.read_text(encoding="utf-8"), render_ingestion_contract(Path(".")))


class ModelHealthTests(unittest.TestCase):
    def _workspace(self, root: Path) -> tuple[Path, str]:
        shard = Path("catalogs/models/01_core_slots.json")
        dest_dir = root / "catalogs" / "models"
        dest_dir.mkdir(parents=True)
        target = dest_dir / shard.name
        shutil.copyfile(shard, target)
        document = json.loads(target.read_text(encoding="utf-8"))
        slot_id = next(
            str(item["model_id"]) for item in document["models"] if item.get("status") != "paused"
        )
        feedback = {
            "slot_outcomes": {
                slot_id: {
                    "model_id": slot_id,
                    "failure_counts": {"provider_timeout": 2, "billing_required": 1},
                }
            }
        }
        quota = {
            "version": 1,
            "buckets": {},
            "slot_cooldowns": {f"bucket|{slot_id}": {"pressure_count": 2, "cooldown_until": 0}},
        }
        (root / "ledger").mkdir()
        (root / "feedback.json").write_text(json.dumps(feedback), encoding="utf-8")
        (root / "quota.json").write_text(json.dumps(quota), encoding="utf-8")
        return target, slot_id

    def _request(
        self, root: Path, *, apply: bool, schema: Path | None = None
    ) -> ModelHealthRequest:
        return ModelHealthRequest(
            workspace_root=root,
            apply=apply,
            probe=True,
            quota_state_path=root / "quota.json",
            routing_feedback_path=root / "feedback.json",
            schema_path=schema or Path("catalogs/schemas/models.json"),
        )

    def test_dry_run_proposes_pause_and_apply_updates_the_shard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shard, slot_id = self._workspace(root)
            before = shard.read_bytes()

            def _probe(_slot: Mapping[str, Any]) -> Sequence[str]:
                return ["replacement-upstream"]

            dry = maintain_model_slots(
                self._request(root, apply=False),
                probe_fn=_probe,
                local_discovery={"any_reachable": False, "discovered_models": []},
            )
            self.assertEqual(dry["status"], "dry_run")
            self.assertFalse(dry["catalogs_mutated"])
            self.assertEqual(shard.read_bytes(), before)
            self.assertEqual(dry["proposals"][0]["model_id"], slot_id)
            self.assertEqual(dry["proposals"][0]["proposed_status"], "paused")
            self.assertEqual(
                dry["proposals"][0]["suggested_upstream_models"], ["replacement-upstream"]
            )

            applied = maintain_model_slots(
                self._request(root, apply=True),
                probe_fn=_probe,
                local_discovery={"any_reachable": False, "discovered_models": []},
            )
            self.assertEqual(applied["status"], "applied")
            self.assertTrue(applied["catalogs_mutated"])
            updated = json.loads(shard.read_text(encoding="utf-8"))
            paused = next(item for item in updated["models"] if item["model_id"] == slot_id)
            self.assertEqual(paused["status"], "paused")

    def test_apply_keeps_the_shard_when_schema_validation_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shard, _slot_id = self._workspace(root)
            before = shard.read_bytes()
            schema = root / "reject.json"
            schema.write_text(
                json.dumps(
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["not_a_models_catalog"],
                        "properties": {},
                    }
                ),
                encoding="utf-8",
            )
            report = maintain_model_slots(
                self._request(root, apply=True, schema=schema),
                probe_fn=lambda _slot: [],
                local_discovery={"any_reachable": False, "discovered_models": []},
            )
            self.assertEqual(report["status"], "blocked")
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(shard.read_bytes(), before)


class UnifiedCliTests(unittest.TestCase):
    def test_five_verbs_dispatch_with_smart_defaults(self) -> None:
        seen: list[tuple[str, Any]] = []

        def _capture(name: str):
            def _run(args: Any) -> int:
                seen.append((name, args))
                return 0

            return _run

        handlers = {
            name: _capture(name)
            for name in ("doctor", "check", "ingest", "build", "maintain", "triage")
        }
        commands = [
            ["doctor"],
            ["check", "Summarize the ledger."],
            ["ingest", "batch.json"],
            ["ingest", "--export-contract"],
            ["build", "Edit the helper.", "--dry-run"],
            ["maintain", "--apply"],
            ["triage", "--from-path", "ideas"],
        ]
        for command in commands:
            self.assertEqual(run_unified_cli(command, handlers=handlers), 0)
        self.assertEqual(
            [item[0] for item in seen],
            ["doctor", "check", "ingest", "ingest", "build", "maintain", "triage"],
        )
        self.assertIn("--auto-probe", doctor_argv(seen[0][1]))
        check = check_argv(seen[1][1])
        self.assertIn("--gate-loop", check)
        self.assertIn("--auto-probe", check)
        self.assertIn("--expect-audit-verdict", check)
        self.assertIn("Summarize the ledger.", check)
        self.assertEqual(ingest_argv(seen[2][1]), ["--input", "batch.json", "--workspace", "."])
        exported = ingest_argv(seen[3][1])
        self.assertIsNotNone(exported)
        assert exported is not None
        self.assertEqual(exported[:2], ["--export-contract", "--workspace"])
        built = build_argv(seen[4][1])
        self.assertIn("--auto-probe", built)
        self.assertIn("--dry-run", built)
        self.assertTrue(seen[5][1].apply)


class DogfoodTaskFileTests(unittest.TestCase):
    def test_task_names_an_existing_file_and_the_snapshot_includes_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "pkg" / "list_utils.py"
            target.parent.mkdir()
            target.write_text("def helper():\n    return 1\n", encoding="utf-8")
            seen: list[str] = []

            def _draft(ctx: Mapping[str, Any]) -> Mapping[str, Any]:
                seen.append(str(ctx.get("target_file_context", "")))
                return {"error": "recorded"}

            run_dogfood_builder_loop(
                "Inspect list_utils.py and add a concise docstring to one helper function.",
                root,
                drafter_callback=_draft,
                max_retries=0,
                catalog_root=Path("."),
            )
            self.assertTrue(seen)
            self.assertIn("def helper():", seen[0])
            self.assertIn("pkg/list_utils.py", seen[0])


class RoadmapRankTests(unittest.TestCase):
    def test_archive_and_ranking(self) -> None:
        selected = select_next_roadmap_slice(Path("."), include_in_progress=True)
        planned = select_next_roadmap_slice(Path("."))
        forward = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        open_ids = {item["slice_id"] for item in forward["slices"]}
        self.assertIn(selected["selected_slice"]["slice_id"], open_ids)
        self.assertEqual(selected["selected_slice"]["status"], "planned")
        self.assertIn(
            selected["selected_slice"]["priority_tier"], {"immediate", "near_term", "later"}
        )
        self.assertEqual(
            planned["selected_slice"]["slice_id"], selected["selected_slice"]["slice_id"]
        )
        self.assertIn(
            planned["selected_slice"]["priority_tier"], {"immediate", "near_term", "later"}
        )
        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        archived = {item["slice_id"]: item for item in completed["completed_slices"]}
        done = archived["sandboxed-tool-calling-and-claim-grounding"]
        self.assertEqual(
            (done["status"], done["pr_ref"], done["merged_commit"]), ("completed", "#121", _SHA)
        )
        archived_cli = archived["cli-simplification-model-health-and-contract-export"]
        self.assertEqual(
            (archived_cli["status"], archived_cli["pr_ref"], archived_cli["merged_commit"]),
            ("completed", "#122", _CLI_SHA),
        )
        self.assertIn("notebooklm-catalog-population-and-gap-discovery", archived)
        self.assertNotIn("sandboxed-tool-calling-and-claim-grounding", open_ids)
        self.assertNotIn("cli-simplification-model-health-and-contract-export", open_ids)
        self.assertNotIn("notebooklm-catalog-population-and-gap-discovery", open_ids)
        current = next(
            item
            for item in forward["slices"]
            if item["slice_id"] == selected["selected_slice"]["slice_id"]
        )
        self.assertEqual(current["status"], "planned")
        ui = next(
            item
            for item in forward["slices"]
            if item["slice_id"] == "thin-local-ui-and-edge-bridge"
        )
        self.assertIn(ui["priority_signals"]["priority_tier"], {"near_term", "deferred"})


if __name__ == "__main__":
    unittest.main()
