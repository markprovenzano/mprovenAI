"""Offline synthetic tests for onboard-model hardening and discover-trending accuracy fixes."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import unittest
from collections.abc import Sequence
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.cli import build_unified_cli_parser, run_unified_cli
from adapters.onboarding_parts.model_onboard_cli import (
    ModelOnboardRequest,
    format_warehouse_onboard_summary,
    onboard_model_slot,
)
from adapters.onboarding_parts.model_onboard_synth import (
    select_target_model_shard,
    synthesize_model_entry,
)
from adapters.onboarding_parts.model_onboard_warehouse import onboard_models_from_warehouse
from adapters.onboarding_parts.trending_normalize import (
    load_catalog_lineage_index,
    load_warehouse_evaluated_index,
    normalize_and_deduplicate_candidates,
)
from adapters.transport import HttpTransportResponse
from adapters.trending_model_scout import discover_trending_models, format_trending_models_table

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.catalog_hygiene_checks.normalization import validate_catalog_normalization
from mprovenAI.harness.code_check_rules.model_readiness import model_activation_check
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector


def _seed_warehouse(db_path: Path, rows: Sequence[tuple[Any, ...]]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE dim_models (
                model_sk INTEGER PRIMARY KEY,
                slot_id TEXT,
                provider TEXT,
                upstream_model TEXT
            );
            CREATE TABLE fact_trials (
                trial_sk INTEGER PRIMARY KEY,
                model_sk INTEGER,
                observed_at_utc TEXT,
                is_capability_trial INTEGER DEFAULT 1,
                excluded_from_capability INTEGER DEFAULT 0
            );
            CREATE TABLE v_model_behavior_dossier (
                slot_id TEXT,
                provider TEXT,
                upstream_model TEXT,
                canonical_lineage TEXT,
                trial_count INTEGER,
                pass_rate REAL
            );
            """
        )
        for idx, (
            slot_id,
            provider,
            upstream,
            lineage,
            trials,
            pass_rate,
            observed_at,
        ) in enumerate(rows, start=1):
            conn.execute(
                "INSERT INTO dim_models VALUES (?, ?, ?, ?)",
                (idx, slot_id, provider, upstream),
            )
            conn.execute(
                "INSERT INTO fact_trials VALUES (?, ?, ?, 1, 0)",
                (idx, idx, observed_at),
            )
            conn.execute(
                "INSERT INTO v_model_behavior_dossier VALUES (?, ?, ?, ?, ?, ?)",
                (slot_id, provider, upstream, lineage, trials, pass_rate),
            )
        conn.commit()
    finally:
        conn.close()


class TestOnboardModelHardeningAndWarehousePR(unittest.TestCase):
    """Verify provider-aware sharding, sibling inheritance, and warehouse PR self-graduation."""

    def test_provider_aware_shard_routing_never_spills_into_nvidia_shard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            shutil.copytree(Path("catalogs"), ws / "catalogs")

            # Live 03_cloud_provider_slots.json is 658 lines -> non-NVIDIA overflows to 05 shard
            groq_shard = select_target_model_shard(ws, is_local=False, provider="groq")
            cohere_shard = select_target_model_shard(ws, is_local=False, provider="cohere")
            gemini_shard = select_target_model_shard(ws, is_local=False, provider="google_gemini")
            nim_shard = select_target_model_shard(ws, is_local=False, provider="nvidia_nim")

            self.assertRegex(groq_shard.name, r"^\d{2}_graduated_cloud_slots\.json$")
            self.assertRegex(cohere_shard.name, r"^\d{2}_graduated_cloud_slots\.json$")
            self.assertRegex(gemini_shard.name, r"^\d{2}_graduated_cloud_slots\.json$")
            self.assertEqual(nim_shard.name, "04_nvidia_nim_candidate_slots.json")

            # Apply a synthetic groq slot -> writes graduated cloud shard & passes gates
            res = onboard_model_slot(
                ModelOnboardRequest(
                    provider="groq",
                    upstream_model="synth-org/synth-fast-24b",
                    secret_backend="bitwarden",
                    apply=True,
                    workspace_root=ws,
                )
            )
            self.assertEqual(res["status"], "applied", res["errors"])
            self.assertRegex(
                res["target_shard"], r"^catalogs/models/\d{2}_graduated_cloud_slots\.json$"
            )
            self.assertTrue((ws / res["target_shard"]).is_file())
            loaded, err = load_catalog_payload(ws / "catalogs/models.json")
            self.assertIsNone(err)
            assert isinstance(loaded, dict)
            self.assertTrue(any(m["model_id"] == res["slot_id"] for m in loaded["models"]))
            self.assertEqual(validate_catalog_normalization(ws), [])
            self.assertEqual(model_activation_check(ws), [])

    def test_sibling_inheritance_and_secret_backend_alignment(self) -> None:
        siblings = [
            {
                "model_id": "cloud_synth_paused",
                "provider": "synth_cloud",
                "status": "paused",
                "endpoint_url": "https://paused.invalid/v1",
                "secret_ref": "secret://local_env/workspace/paused_key",
                "rpm_limit": 1,
                "tpm_limit": 1000,
            },
            {
                "model_id": "cloud_synth_active",
                "provider": "synth_cloud",
                "status": "active",
                "adapter_type": "openai_compatible",
                "endpoint_url": "https://api.synth-cloud.invalid/v4/{account_id}/v1",
                "models_discovery_url": "https://api.synth-cloud.invalid/v4/{account_id}/models",
                "endpoint_secret_vars": {
                    "account_id": "secret://local_env/workspace/synth_account_id"
                },
                "secret_ref": "secret://local_env/workspace/synth_api_key",
                "quota_pool_key": "synth_cloud:shared_project",
                "quota_bucket_key": "synth_cloud:cloud_synth_active",
                "rpm_limit": 15,
                "tpm_limit": 150000,
                "quota_policy": {
                    "daily_token_limit": 750000,
                    "monthly_budget_usd": 0.0,
                    "daily_request_limit": 250,
                    "quota_source": "provider_header",
                },
            },
        ]
        entry, is_local = synthesize_model_entry(
            ModelOnboardRequest(
                provider="synth_cloud",
                upstream_model="synth-fast-14b",
                secret_backend="bitwarden",
            ),
            siblings,
        )
        self.assertFalse(is_local)
        self.assertEqual(
            entry["endpoint_url"], "https://api.synth-cloud.invalid/v4/{account_id}/v1"
        )
        self.assertEqual(
            entry["models_discovery_url"],
            "https://api.synth-cloud.invalid/v4/{account_id}/models",
        )
        self.assertEqual(entry["quota_pool_key"], "synth_cloud:shared_project")
        self.assertEqual(entry["quota_bucket_key"], f"synth_cloud:{entry['model_id']}")
        self.assertEqual(entry["rpm_limit"], 15)
        self.assertEqual(entry["tpm_limit"], 150000)
        self.assertEqual(entry["quota_policy"]["daily_request_limit"], 250)
        self.assertEqual(entry["secret_ref"], "secret://bitwarden/workspace/synth_api_key")
        self.assertEqual(
            entry["endpoint_secret_vars"]["account_id"],
            "secret://bitwarden/workspace/synth_account_id",
        )

        # Explicit CLI flags are not overridden by sibling defaults or --secret-backend
        explicit_entry, _ = synthesize_model_entry(
            ModelOnboardRequest(
                provider="synth_cloud",
                upstream_model="synth-fast-14b",
                endpoint_url="https://custom.synth.invalid/v1",
                secret_ref="secret://os_keyring/workspace/custom_key",
                secret_backend="bitwarden",
            ),
            siblings,
        )
        self.assertEqual(explicit_entry["endpoint_url"], "https://custom.synth.invalid/v1")
        self.assertEqual(explicit_entry["secret_ref"], "secret://os_keyring/workspace/custom_key")

    def _setup_warehouse_workspace(self, ws: Path) -> Path:
        shutil.copytree(Path("catalogs"), ws / "catalogs")
        (ws / "catalogs" / "models_retired.json").write_text(
            json.dumps(
                {
                    "retired_models": [
                        {
                            "slot_id": "synth_retired_slot",
                            "provider": "groq",
                            "upstream_model": "synth-retired-70b",
                            "retired_reason": "upstream_deprecated",
                            "retired_at": "2026-01-01T00:00:00Z",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        db_path = ws / "eval_warehouse.sqlite"
        _seed_warehouse(
            db_path,
            [
                (
                    "cloud_groq_fast",
                    "groq",
                    "synth-org/synth-grad-14b",
                    "synth-grad-14b",
                    8,
                    0.95,
                    "2026-12-20T12:00:00Z",
                ),
                (
                    "cloud_cohere_compat",
                    "cohere",
                    "synth-cohere-20b",
                    "synth-cohere-20b",
                    5,
                    0.9,
                    "2026-12-21T08:30:00Z",
                ),
                (
                    "cloud_groq_fast",
                    "groq",
                    "synth-whisper-stt-v3",
                    "synth-whisper-stt-v3",
                    10,
                    1.0,
                    "2026-12-21T09:00:00Z",
                ),
                (
                    "cloud_groq_fast",
                    "groq",
                    "synth-retired-70b",
                    "synth-retired-70b",
                    10,
                    0.99,
                    "2026-12-21T09:00:00Z",
                ),
                (
                    "cloud_groq_fast",
                    "groq",
                    "synth-low-sample-8b",
                    "synth-low-sample-8b",
                    2,
                    1.0,
                    "2026-12-21T09:00:00Z",
                ),
            ],
        )
        return db_path

    def test_single_model_warehouse_priors_and_batch_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            db_path = self._setup_warehouse_workspace(ws)

            with patch.dict(os.environ, {"MPROVEN_ANALYTICS_DB_PATH": str(db_path)}):
                single = onboard_model_slot(
                    ModelOnboardRequest(
                        provider="groq",
                        upstream_model="synth-org/synth-grad-14b",
                        workspace_root=ws,
                    )
                )
            self.assertTrue(single["warehouse_priors_seeded"])
            self.assertEqual(single["model_entry"]["eval_priors"]["sample_count"], 8)
            self.assertEqual(single["model_entry"]["eval_priors"]["gate_pass_rate"], 0.95)
            self.assertEqual(
                single["model_entry"]["eval_priors"]["last_evaluated_at"],
                "2026-12-20T12:00:00Z",
            )

            dry = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                secret_backend="bitwarden",
                apply=False,
            )
            self.assertEqual(dry["status"], "dry_run")
            self.assertFalse(dry["catalogs_mutated"])
            self.assertEqual(dry["candidate_count"], 2)
            self.assertEqual(dry["skipped_counts"]["non_chat"], 1)
            self.assertEqual(dry["skipped_counts"]["already_cataloged_or_retired"], 1)
            self.assertEqual(dry["skipped_counts"]["below_floor"], 1)
            self.assertTrue(
                all(
                    re.fullmatch(
                        r"catalogs/models/\d{2}_graduated_cloud_slots\.json", c["target_shard"]
                    )
                    and c["validation_status"] == "valid"
                    for c in dry["candidates"]
                )
            )
            summary_txt = format_warehouse_onboard_summary(dry)
            self.assertIn("Catalogs mutated: False", summary_txt)
            self.assertEqual(negative_framing_detector(summary_txt), [])
            self.assertEqual(stateful_drift_detector(summary_txt), [])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = run_unified_cli(
                    [
                        "onboard-model",
                        "--from-warehouse",
                        "--analytics-db",
                        str(db_path),
                        "--workspace",
                        str(ws),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            cli_payload = json.loads(buf.getvalue())
            self.assertEqual(cli_payload["mode"], "from_warehouse")
            self.assertFalse(cli_payload["catalogs_mutated"])

    def test_from_warehouse_apply_open_pr_and_gate_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            db_path = self._setup_warehouse_workspace(ws)

            grad_shard = ws / "catalogs" / "models" / "05_graduated_cloud_slots.json"
            grad_before = grad_shard.read_bytes() if grad_shard.is_file() else None
            cap_files = sorted((ws / "catalogs" / "model_capabilities").glob("*.json"))
            prof_files = sorted((ws / "catalogs" / "onboarding_profiles").glob("*.json"))
            cap_before = {p: p.read_bytes() for p in cap_files}
            prof_before = {p: p.read_bytes() for p in prof_files}
            rolled = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                apply=True,
                open_pr=True,
                gates_runner=lambda _root: ["synth_gate: synthetic failure"],
            )
            self.assertEqual(rolled["status"], "blocked")
            self.assertTrue(rolled["rolled_back"])
            self.assertFalse(rolled["catalogs_mutated"])
            if grad_before is None:
                self.assertFalse(grad_shard.exists())
            else:
                self.assertEqual(grad_shard.read_bytes(), grad_before)
            self.assertEqual({p: p.read_bytes() for p in cap_files}, cap_before)
            self.assertEqual({p: p.read_bytes() for p in prof_files}, prof_before)

            recorded_cmds: list[tuple[str, ...]] = []

            def _mock_cmd(argv: Sequence[str], _cwd: Path) -> tuple[int, str, str]:
                cmd = tuple(str(a) for a in argv)
                recorded_cmds.append(cmd)
                if cmd[:3] == ("git", "rev-parse", "--abbrev-ref"):
                    return 0, "main\n", ""
                if cmd[:3] == ("gh", "pr", "create"):
                    self.assertIn("--body-file", cmd)
                    body_path = Path(cmd[cmd.index("--body-file") + 1])
                    self.assertTrue(body_path.is_file())
                    self.assertIn("synth-grad-14b", body_path.read_text(encoding="utf-8"))
                    return 0, "https://github.com/markprovenzano/mprovenAI/pull/999\n", ""
                return 0, "", ""

            opened = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                limit=1,
                secret_backend="bitwarden",
                apply=True,
                open_pr=True,
                gates_runner=lambda _root: [],
                run_command=_mock_cmd,
                clock=lambda: datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC),
            )
            self.assertEqual(opened["status"], "applied", opened["errors"])
            self.assertTrue(opened["catalogs_mutated"])
            self.assertEqual(opened["candidate_count"], 1)
            self.assertEqual(opened["pr_result"]["status"], "opened")
            self.assertEqual(
                opened["pr_result"]["pr_url"],
                "https://github.com/markprovenzano/mprovenAI/pull/999",
            )
            self.assertTrue(any(c[:3] == ("gh", "pr", "create") for c in recorded_cmds))
            self.assertFalse(any("merge" in c for c in recorded_cmds))
            self.assertEqual(validate_catalog_normalization(ws), [])
            self.assertEqual(model_activation_check(ws), [])


class TestDiscoverTrendingAccuracyFixes(unittest.TestCase):
    """Verify fit-first ranking, --known-fit-only, lineage parity, and MMDD deduplication."""

    def test_fit_first_ranking_and_known_fit_only(self) -> None:
        raw_items = [
            {
                "source": "huggingface",
                "model_id": "synth-org/Synth-Giant-Mystery",
                "display_name": "Synth Giant Mystery",
                "refs": ["https://huggingface.co/synth-org/Synth-Giant-Mystery"],
                "tags": ["text-generation"],
                "metadata": {"type": "chat"},
                "source_rank": 1,
                "metrics": {"trending_score": 500, "downloads": 900000, "likes": 5000},
            },
            {
                "source": "huggingface",
                "model_id": "synth-org/Synth-Confirmed-14B-Instruct",
                "display_name": "Synth Confirmed 14B",
                "refs": ["https://huggingface.co/synth-org/Synth-Confirmed-14B-Instruct"],
                "tags": ["text-generation"],
                "metadata": {"type": "chat"},
                "source_rank": 2,
                "metrics": {"trending_score": 40, "downloads": 2000, "likes": 20},
            },
        ]
        ranked = normalize_and_deduplicate_candidates(
            raw_items,
            vram_gb=32.0,
            catalog_index=(set(), set()),
            warehouse_index=(set(), set()),
            catalogs_dir=Path("catalogs"),
        )
        ids = [c["canonical_id"] for c in ranked["candidates"]]
        self.assertEqual(ids, ["synth-confirmed-14b", "synth-giant-mystery"])
        self.assertTrue(ranked["candidates"][0]["vram_fit_local"])
        self.assertFalse(ranked["candidates"][1]["vram_fit_local"])

        strict = normalize_and_deduplicate_candidates(
            raw_items,
            vram_gb=32.0,
            catalog_index=(set(), set()),
            warehouse_index=(set(), set()),
            catalogs_dir=Path("catalogs"),
            known_fit_only=True,
        )
        self.assertEqual([c["canonical_id"] for c in strict["candidates"]], ["synth-confirmed-14b"])
        self.assertEqual(strict["excluded_counts"]["unknown_vram"], 1)

        parser = build_unified_cli_parser()
        parsed = parser.parse_args(["discover-trending", "--known-fit-only", "--no-prompt"])
        self.assertTrue(parsed.known_fit_only)

    def test_catalog_and_warehouse_lineage_parity_and_mmdd_dedup(self) -> None:
        models_cat = {
            "models": [
                {
                    "model_id": "mod-synth-glimmer-15-30b",
                    "upstream_model": "synth-glimmer-1.5",
                    "status": "planned",
                },
                {
                    "model_id": "local_synth_sizeless",
                    "upstream_model": "synth-alpha-2.0:latest",
                    "status": "active",
                },
                {
                    "model_id": "local_synth_explicit_8b",
                    "upstream_model": "synth-llama-3.3:8b",
                    "status": "active",
                },
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "eval_warehouse.sqlite"
            _seed_warehouse(
                db_path,
                [
                    (
                        "mod-synth-glimmer-15-30b",
                        "local_gpu",
                        "synth-glimmer-1.5:latest",
                        "synth-glimmer-1.5",
                        6,
                        0.92,
                        "2026-12-20T00:00:00Z",
                    ),
                ],
            )
            cat_index = load_catalog_lineage_index(
                Path("."), models_catalog=models_cat, onboarding_profiles={"profiles": []}
            )
            wh_lin, wh_keys, checked = load_warehouse_evaluated_index(
                Path("."), analytics_db_path=db_path
            )
            self.assertTrue(checked)

            raw_items = [
                {
                    "source": "openrouter",
                    "model_id": "synth-org/synth-glimmer-1.5-30b:free",
                    "display_name": "Synth Glimmer 1.5 30B",
                    "refs": ["openrouter:synth-org/synth-glimmer-1.5-30b:free"],
                    "tags": ["open_weight"],
                    "metadata": {"architecture": {"modality": "text->text"}},
                    "source_rank": 1,
                    "metrics": {"created": 100},
                },
                {
                    "source": "openrouter",
                    "model_id": "synth-org/synth-glimmer-1.5-14b:free",
                    "display_name": "Synth Glimmer 1.5 14B",
                    "refs": ["openrouter:synth-org/synth-glimmer-1.5-14b:free"],
                    "tags": ["open_weight"],
                    "metadata": {"architecture": {"modality": "text->text"}},
                    "source_rank": 2,
                    "metrics": {"created": 90},
                },
                {
                    "source": "openrouter",
                    "model_id": "synth-org/synth-alpha-2.0-14b:free",
                    "display_name": "Synth Alpha 2.0 14B",
                    "refs": ["openrouter:synth-org/synth-alpha-2.0-14b:free"],
                    "tags": ["open_weight"],
                    "metadata": {"architecture": {"modality": "text->text"}},
                    "source_rank": 3,
                    "metrics": {"created": 80},
                },
                {
                    "source": "openrouter",
                    "model_id": "synth-org/synth-llama-3.3-24b:free",
                    "display_name": "Synth Llama 3.3 24B",
                    "refs": ["openrouter:synth-org/synth-llama-3.3-24b:free"],
                    "tags": ["open_weight"],
                    "metadata": {"architecture": {"modality": "text->text"}},
                    "source_rank": 4,
                    "metrics": {"created": 70},
                },
                {
                    "source": "huggingface",
                    "model_id": "synth-org/Synth-Release-24B-1214",
                    "display_name": "Synth Release 24B 1214",
                    "refs": ["https://huggingface.co/synth-org/Synth-Release-24B-1214"],
                    "tags": ["text-generation"],
                    "metadata": {"type": "chat"},
                    "source_rank": 1,
                    "metrics": {"trending_score": 80},
                },
                {
                    "source": "openrouter",
                    "model_id": "synth-org/synth-release-24b-1017-instruct:free",
                    "display_name": "Synth Release 24B 1017",
                    "refs": ["openrouter:synth-org/synth-release-24b-1017-instruct:free"],
                    "tags": ["open_weight"],
                    "metadata": {"architecture": {"modality": "text->text"}},
                    "source_rank": 5,
                    "metrics": {"created": 60},
                },
            ]
            res = normalize_and_deduplicate_candidates(
                raw_items,
                vram_gb=32.0,
                catalog_index=cat_index,
                warehouse_index=(wh_lin, wh_keys),
                catalogs_dir=Path("catalogs"),
                include_cataloged=True,
            )
            by_id = {c["canonical_id"]: c for c in res["candidates"]}
            # mod-synth-glimmer-15-30b / synth-glimmer-1.5:latest matches 30b in catalog & warehouse
            self.assertTrue(by_id["synth-glimmer-1.5-30b"]["already_in_catalog"])
            self.assertTrue(by_id["synth-glimmer-1.5-30b"]["already_evaluated_in_warehouse"])
            # Different size 14b is NOT falsely matched to the 30b slot
            self.assertFalse(by_id["synth-glimmer-1.5-14b"]["already_in_catalog"])
            # Sizeless catalog entry matches 14b
            self.assertTrue(by_id["synth-alpha-2.0-14b"]["already_in_catalog"])
            # Explicit 8b catalog entry does NOT false-match 24b
            self.assertFalse(by_id["synth-llama-3.3-24b"]["already_in_catalog"])
            # 4-digit MMDD snapshots (-1214 and -1017) deduplicate into one canonical candidate
            self.assertIn("synth-release-24b", by_id)
            self.assertNotIn("synth-release-24b-1214", by_id)
            self.assertNotIn("synth-release-24b-1017", by_id)
            self.assertEqual(by_id["synth-release-24b"]["sources"], ["huggingface", "openrouter"])

            # End-to-end discover_trending_models with --known-fit-only
            def _fake_http(url: str, _hdrs: Any, _to: int) -> HttpTransportResponse:
                if "huggingface.co" in url:
                    return HttpTransportResponse(
                        status_code=200,
                        body=json.dumps(
                            [
                                {
                                    "id": "synth-org/Synth-Mystery-Huge",
                                    "pipeline_tag": "text-generation",
                                    "trendingScore": 300,
                                },
                                {
                                    "id": "synth-org/Synth-Release-24B-1214",
                                    "pipeline_tag": "text-generation",
                                    "trendingScore": 50,
                                },
                            ]
                        ),
                        headers={},
                    )
                if "ollama.com" in url:
                    return HttpTransportResponse(status_code=200, body='{"models": []}', headers={})
                return HttpTransportResponse(status_code=200, body='{"data": []}', headers={})

            report = discover_trending_models(
                workspace_root=Path("."),
                vram_gb=32.0,
                known_fit_only=True,
                models_catalog={"models": []},
                onboarding_profiles={"profiles": []},
                http_transport=_fake_http,
                clock=lambda: 1000.0,
            )
            self.assertTrue(report["known_fit_only"])
            self.assertEqual(
                [c["canonical_id"] for c in report["candidates"]], ["synth-release-24b"]
            )
            table = format_trending_models_table(report)
            self.assertIn("unknown_vram=1", table)
            self.assertIn("Catalogs mutated: False", table)


if __name__ == "__main__":
    unittest.main()
