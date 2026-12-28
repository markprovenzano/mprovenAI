"""Synthetic regression tests for TTY shard hang, onboard contract sync, and sharded entry caps."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.cli import build_unified_cli_parser
from adapters.ingest_parts.companion_shards import (
    select_capability_shard,
    select_onboarding_profile_shard,
)
from adapters.ingest_parts.contract_export import write_ingestion_contract
from adapters.onboarding_parts.model_onboard_cli import ModelOnboardRequest, onboard_model_slot
from adapters.onboarding_parts.model_onboard_shards import select_target_model_shard
from adapters.onboarding_parts.model_onboard_warehouse import onboard_models_from_warehouse
from adapters.secret_parts.bitwarden import BitwardenCommandResult
from adapters.secret_parts.unlock_prompt import offer_bitwarden_unlock
from scripts import quiet_checks_core, quiet_checks_timings

from mprovenAI.harness.catalog_hygiene import audit_catalog_hygiene

_SECRETS_CATALOG = {
    "adapters": [
        {
            "id": "bitwarden",
            "adapter_type": "password_manager",
            "status": "active",
            "preference_rank": 1,
        }
    ]
}


def _seed_warehouse(db_path: Path, rows: Sequence[tuple[Any, ...]]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            "CREATE TABLE dim_models (model_sk INTEGER PRIMARY KEY, slot_id TEXT, "
            "provider TEXT, upstream_model TEXT);\n"
            "CREATE TABLE fact_trials (trial_sk INTEGER PRIMARY KEY, model_sk INTEGER, "
            "observed_at_utc TEXT, is_capability_trial INTEGER DEFAULT 1, "
            "excluded_from_capability INTEGER DEFAULT 0);\n"
            "CREATE TABLE v_model_behavior_dossier (slot_id TEXT, provider TEXT, "
            "upstream_model TEXT, canonical_lineage TEXT, trial_count INTEGER, pass_rate REAL);\n"
        )
        for idx, (sid, prov, up, lin, trials, prate, obs) in enumerate(rows, start=1):
            conn.execute("INSERT INTO dim_models VALUES (?, ?, ?, ?)", (idx, sid, prov, up))
            conn.execute("INSERT INTO fact_trials VALUES (?, ?, ?, 1, 0)", (idx, idx, obs))
            conn.execute(
                "INSERT INTO v_model_behavior_dossier VALUES (?, ?, ?, ?, ?, ?)",
                (sid, prov, up, lin, trials, prate),
            )
        conn.commit()
    finally:
        conn.close()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


class TestTtyShardHangGuards(unittest.TestCase):
    """Verify DEVNULL stdin in quiet check runners and unittest guard in unlock_prompt."""

    def test_default_runner_and_sysmon_probe_pass_devnull_stdin(self) -> None:
        captured: list[dict[str, Any]] = []

        def _fake_run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured.append({"argv": list(argv), **kwargs})
            return subprocess.CompletedProcess(list(argv), 0, "--core=CORE", "")

        with patch("scripts.quiet_checks_core.subprocess.run", side_effect=_fake_run):
            quiet_checks_core.default_runner(["python", "-V"], Path("."), {})
        with (
            patch("scripts.quiet_checks_timings.subprocess.run", side_effect=_fake_run),
            tempfile.TemporaryDirectory() as tmp,
        ):
            core_args = quiet_checks_timings.detect_coverage_core_args(
                "python", Path(tmp), {}, version_info=(3, 14)
            )
        self.assertEqual(core_args, ("--core=sysmon",))
        self.assertEqual(len(captured), 2)
        for call in captured:
            self.assertIs(call.get("stdin"), subprocess.DEVNULL)

    def test_offer_bitwarden_unlock_skips_real_input_under_unittest_but_honors_injected(
        self,
    ) -> None:
        base: dict[str, Any] = {
            "secret_backend": None,
            "no_prompt": False,
            "stdin_is_tty": True,
            "secrets_catalog": _SECRETS_CATALOG,
            "command_runner": lambda _a: BitwardenCommandResult(0, "synth-session\n", ""),
            "notice": lambda _m: None,
        }
        env_real: dict[str, str] = {}
        with patch("builtins.input", side_effect=AssertionError("real input called")):
            self.assertFalse(offer_bitwarden_unlock(environ=env_real, **base))
        self.assertNotIn("BW_SESSION", env_real)

        env_inj: dict[str, str] = {}
        self.assertTrue(offer_bitwarden_unlock(environ=env_inj, input_fn=lambda _p: "y", **base))
        self.assertEqual(env_inj["BW_SESSION"], "synth-session")


class TestOnboardModelContractSyncAndNoPrompt(unittest.TestCase):
    """Verify onboard-model refreshes docs/INGESTION_CONTRACT.md, rolls back, and takes flag."""

    def _setup_ws_with_contract(self, root: Path) -> Path:
        shutil.copytree(Path("catalogs"), root / "catalogs")
        write_ingestion_contract(root)
        db_path = root / "eval_warehouse.sqlite"
        row = (
            "cloud_groq_fast",
            "groq",
            "synth-org/synth-contract-24b",
            "synth-contract-24b",
            5,
            0.95,
            "2026-12-22T00:00:00Z",
        )
        _seed_warehouse(db_path, [row])
        return db_path

    def test_warehouse_open_pr_refreshes_commits_and_rolls_back_ingestion_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            db_path = self._setup_ws_with_contract(ws)
            contract_path = ws / "docs" / "INGESTION_CONTRACT.md"
            original_bytes = contract_path.read_bytes()

            # 1. Failing run_gates rolls back docs/INGESTION_CONTRACT.md to exact original bytes.
            rolled = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                apply=True,
                open_pr=True,
                gates_runner=lambda _root: ["synth_gate: intentional block"],
            )
            self.assertEqual(rolled["status"], "blocked")
            self.assertTrue(rolled["rolled_back"])
            self.assertEqual(contract_path.read_bytes(), original_bytes)

            # 2. Passing run_gates refreshes docs/INGESTION_CONTRACT.md and passes it to git add.
            recorded: list[tuple[str, ...]] = []

            def _mock_cmd(argv: Sequence[str], _cwd: Path) -> tuple[int, str, str]:
                cmd = tuple(str(a) for a in argv)
                recorded.append(cmd)
                if cmd[:3] == ("git", "rev-parse", "--abbrev-ref"):
                    return 0, "main\n", ""
                if cmd[:3] == ("gh", "pr", "create"):
                    return 0, "https://github.com/markprovenzano/mprovenAI/pull/998\n", ""
                return 0, "", ""

            opened = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                apply=True,
                open_pr=True,
                gates_runner=lambda _root: [],
                run_command=_mock_cmd,
                clock=lambda: datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC),
            )
            self.assertEqual(opened["status"], "applied", opened["errors"])
            self.assertIn("docs/INGESTION_CONTRACT.md", opened["written_files"])
            new_slot_id = str(opened["candidates"][0]["slot_id"])
            updated_text = contract_path.read_text(encoding="utf-8")
            self.assertIn(f"`{new_slot_id}`", updated_text)
            git_add_cmds = [cmd for cmd in recorded if cmd[:2] == ("git", "add")]
            self.assertEqual(len(git_add_cmds), 1)
            self.assertIn("docs/INGESTION_CONTRACT.md", git_add_cmds[0])

    def test_single_slot_apply_refreshes_contract_and_parser_accepts_no_prompt(self) -> None:
        parser = build_unified_cli_parser()
        parsed = parser.parse_args(["onboard-model", "--from-warehouse", "--no-prompt", "--json"])
        self.assertTrue(parsed.no_prompt)
        self.assertTrue(parsed.from_warehouse)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            shutil.copytree(Path("catalogs"), ws / "catalogs")
            write_ingestion_contract(ws)
            res = onboard_model_slot(
                ModelOnboardRequest(
                    provider="groq",
                    upstream_model="synth-org/synth-single-12b",
                    slot_id="cloud_groq_synth_single_12b",
                    apply=True,
                    workspace_root=ws,
                )
            )
            self.assertEqual(res["status"], "applied", res["errors"])
            self.assertIn("docs/INGESTION_CONTRACT.md", res["written_files"])
            contract_text = (ws / "docs" / "INGESTION_CONTRACT.md").read_text(encoding="utf-8")
            self.assertIn("`cloud_groq_synth_single_12b`", contract_text)


class TestShardedEntryCapsAndOverflowSelection(unittest.TestCase):
    """Verify per-shard max_recommended_entries audit and overflow shard entry headroom."""

    def _build_sharded_workspace(self, root: Path, shards: dict[str, list[dict[str, Any]]]) -> None:
        cat_dir = root / "catalogs"
        item_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["model_id"],
            "properties": {"model_id": {"type": "string"}},
        }
        _write_json(
            cat_dir / "schemas" / "models.json",
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "additionalProperties": False,
                "required": ["models"],
                "properties": {"models": {"type": "array", "items": item_schema}},
            },
        )
        reg = {
            "catalog_file": "models.json",
            "schema_path": "catalogs/schemas/models.json",
            "collection_key": "models",
            "entry_id_field": "model_id",
            "retention_class": "long_term_foundation",
            "allow_retirement": False,
            "onboarding_status": "active",
            "curation_policy": {
                "max_recommended_lines": 500,
                "max_recommended_entries": 4,
                "split_strategy": "split_by_domain_category",
                "overlap_watch_targets": [],
                "split_plan_note": "Sharded domain folders under catalogs/models/.",
            },
            "entry_onboarding_requirements": {
                "require_schema_validation": True,
                "require_unique_id": True,
                "require_positive_framing": True,
                "require_secret_scan": True,
                "required_fields": ["model_id"],
                "cross_catalog_checks": [],
            },
            "description": "Synthetic sharded model catalog.",
        }
        _write_json(
            root / "meta.json",
            {
                "protected_retention_classes": ["protected_core", "long_term_foundation"],
                "catalog_registry": [reg],
            },
        )
        for name, items in shards.items():
            _write_json(cat_dir / "models" / name, {"models": items})

    def test_audit_catalog_hygiene_evaluates_sharded_entry_caps_per_shard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Combined total = 6 > max_recommended_entries (4), each shard = 3 <= 4 -> clean!
            self._build_sharded_workspace(
                root,
                {
                    "01_a.json": [{"model_id": "m1"}, {"model_id": "m2"}, {"model_id": "m3"}],
                    "02_b.json": [{"model_id": "m4"}, {"model_id": "m5"}, {"model_id": "m6"}],
                },
            )
            clean = audit_catalog_hygiene(
                root, meta_path=root / "meta.json", gates_path=root / "missing_gates.json"
            )
            self.assertEqual((clean["errors"], clean["oversized_catalogs"]), ([], []))

            # Single shard with 5 entries > max_recommended_entries (4) -> flagged!
            _write_json(
                root / "catalogs" / "models" / "02_b.json",
                {"models": [{"model_id": f"m{idx}"} for idx in range(4, 9)]},
            )
            flagged = audit_catalog_hygiene(
                root, meta_path=root / "meta.json", gates_path=root / "missing_gates.json"
            )
            self.assertEqual(len(flagged["oversized_catalogs"]), 1)
            ov = flagged["oversized_catalogs"][0]
            self.assertEqual((ov["entries"], ov["max_recommended_entries"]), (5, 4))

    def test_shard_selectors_overflow_when_entry_cap_is_reached_even_within_line_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            c_p = {"max_recommended_lines": 500, "max_recommended_entries": 4}
            reg = [
                (
                    "models.json",
                    {**c_p, "max_recommended_lines": 700, "max_recommended_entries": 2},
                ),
                ("model_capabilities.json", {**c_p, "max_recommended_entries": 2}),
                ("onboarding_profiles.json", {**c_p, "max_recommended_entries": 2}),
            ]
            _write_json(
                ws / "catalogs" / "meta.json",
                {"catalog_registry": [{"catalog_file": n, "curation_policy": p} for n, p in reg]},
            )
            _write_json(
                ws / "catalogs" / "models" / "03_cloud_provider_slots.json",
                {"models": [{"model_id": "a"}, {"model_id": "b"}]},
            )
            _write_json(
                ws / "catalogs" / "model_capabilities" / "02_cloud_capabilities.json",
                {"model_capabilities": [{"model_id": "a"}, {"model_id": "b"}]},
            )
            _write_json(
                ws / "catalogs" / "onboarding_profiles" / "04_cloud_model_profiles.json",
                {"profiles": [{"profile_id": "p1"}, {"profile_id": "p2"}]},
            )
            m_shard = select_target_model_shard(ws, is_local=False, provider="groq")
            m_next = select_target_model_shard(
                ws, is_local=False, provider="groq", projected_entries_by_path={m_shard: 2}
            )
            self.assertEqual(
                (m_shard.name, m_next.name),
                ("05_graduated_cloud_slots.json", "06_graduated_cloud_slots.json"),
            )
            self.assertEqual(
                select_capability_shard(ws, {"runtime_class": "cloud_direct"}).name,
                "03_cloud_capabilities.json",
            )
            prof_rec = {"entity_kind": "model_slot", "deployment_mode": "cloud_api"}
            self.assertEqual(
                select_onboarding_profile_shard(ws, prof_rec).name,
                "05_cloud_model_profiles.json",
            )


if __name__ == "__main__":
    unittest.main()
