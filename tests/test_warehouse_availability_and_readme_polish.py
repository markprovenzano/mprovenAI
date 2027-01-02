"""Offline synthetic tests for multi-host warehouse graduation, live availability, and README."""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.onboarding_parts.model_onboard_availability import resolve_live_local_tags
from adapters.onboarding_parts.model_onboard_cli import format_warehouse_onboard_summary
from adapters.onboarding_parts.model_onboard_exclusions import (
    build_catalog_exclusion_index,
    expand_env_default_expr,
)
from adapters.onboarding_parts.model_onboard_shards import (
    stage_batch_candidates,
    validate_catalog_doc,
)
from adapters.onboarding_parts.model_onboard_synth import (
    ModelOnboardRequest,
    _derive_slot_id,
    synthesize_model_entry,
)
from adapters.onboarding_parts.model_onboard_warehouse import (
    onboard_models_from_warehouse,
    query_warehouse_graduation_candidates,
)

from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.reflect_readme import STATUS_END_MARKER, STATUS_START_MARKER
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data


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
            conn.execute("INSERT INTO fact_trials VALUES (?, ?, ?, 1, 0)", (idx, idx, observed_at))
            conn.execute(
                "INSERT INTO v_model_behavior_dossier VALUES (?, ?, ?, ?, ?, ?)",
                (slot_id, provider, upstream, lineage, trials, pass_rate),
            )
        conn.commit()
    finally:
        conn.close()


class TestMultiHostWarehouseExclusionAndAvailability(unittest.TestCase):
    """Verify provider-scoped exclusions, env/profile parity, and live availability gates."""

    def _make_workspace(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        tmp = tempfile.TemporaryDirectory()
        ws = Path(tmp.name)
        shutil.copytree(Path("catalogs"), ws / "catalogs")
        shard_path = ws / "catalogs" / "models" / "02_workstation_and_direct_slots.json"
        shard = json.loads(shard_path.read_text(encoding="utf-8"))
        base_local = dict(shard["models"][-1])
        shard["models"].extend(
            [
                {
                    **base_local,
                    "model_id": "local_synth_dual_slot",
                    "provider": "local_gpu",
                    "upstream_model": "synth-dual:20b",
                },
                {
                    **base_local,
                    "model_id": "local_synth_env_slot",
                    "provider": "ollama",
                    "upstream_model": "${SYNTH_LOCAL_MODEL:-synth-env-default:24b}",
                },
                {
                    **base_local,
                    "model_id": "local_synth_profile_slot",
                    "provider": "local_gpu",
                    "upstream_model": None,
                },
            ]
        )
        shard_path.write_text(json.dumps(shard, indent=2), encoding="utf-8")

        prof_path = ws / "catalogs" / "onboarding_profiles" / "03_local_model_profiles.json"
        prof_doc = json.loads(prof_path.read_text(encoding="utf-8"))
        prof_doc["profiles"].append(
            {
                "profile_id": "models:local_synth_profile_slot",
                "entity_catalog": "models.json",
                "entity_id": "local_synth_profile_slot",
                "entity_kind": "model",
                "deployment_mode": "local_endpoint",
                "requires_api_key": False,
                "endpoint_template": "http://localhost:11434/v1",
                "default_upstream_model": "synth-profile-default:27b",
                "schema_maturity": "provisional",
                "status": "active",
            }
        )
        prof_path.write_text(json.dumps(prof_doc, indent=2), encoding="utf-8")

        (ws / "catalogs" / "models_retired.json").write_text(
            json.dumps(
                {
                    "retired_models": [
                        {
                            "slot_id": "cloud_groq_synth_retired",
                            "provider": "groq",
                            "upstream_model": "synth-retired-dual-32b",
                            "retired_reason": "upstream_deprecated",
                            "retired_at": "2026-12-01T00:00:00Z",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return tmp, ws

    def test_provider_scoped_exclusions_env_defaults_profiles_and_local_unification(self) -> None:
        self.assertEqual(
            expand_env_default_expr("${MPROVEN_SYNTH_VAR:-synth-tag:27b}"), "synth-tag:27b"
        )
        tmp, ws = self._make_workspace()
        with tmp:
            idx = build_catalog_exclusion_index(ws)
            self.assertTrue(idx.is_excluded("ollama", "synth-dual:20b"))
            self.assertTrue(idx.is_excluded("local_gpu", "synth-env-default:24b"))
            self.assertTrue(idx.is_excluded("ollama", "synth-profile-default:27b"))
            self.assertTrue(idx.is_excluded("local_gpu", "local_openai_compatible_workstation"))
            self.assertTrue(idx.is_excluded("groq", "synth-retired-dual-32b"))
            # Same strong lineages stay eligible on distinct cloud hosts
            self.assertFalse(idx.is_excluded("groq", "synth-org/synth-dual-20b"))
            self.assertFalse(idx.is_excluded("cohere", "synth-retired-dual-32b"))

            db_path = ws / "eval_warehouse.sqlite"
            _seed_warehouse(
                db_path,
                [
                    (
                        "local_synth_dual_slot",
                        "ollama",
                        "synth-dual:20b",
                        "synth-dual-20b",
                        4,
                        0.95,
                        "2026-12-20T01:00:00Z",
                    ),
                    (
                        "local_synth_env_slot",
                        "local_gpu",
                        "synth-env-default:24b",
                        "synth-env-default-24b",
                        5,
                        0.92,
                        "2026-12-20T02:00:00Z",
                    ),
                    (
                        "local_synth_profile_slot",
                        "ollama",
                        "synth-profile-default:27b",
                        "synth-profile-default-27b",
                        5,
                        0.93,
                        "2026-12-20T03:00:00Z",
                    ),
                    (
                        "local_openai_compatible_workstation",
                        "local_gpu",
                        "local_openai_compatible_workstation",
                        "local-openai-compatible-workstation",
                        6,
                        0.91,
                        "2026-12-20T04:00:00Z",
                    ),
                    (
                        "cloud_groq_openai_gpt_oss_120b",
                        "groq",
                        "synth-retired-dual-32b",
                        "synth-retired-dual-32b",
                        6,
                        0.96,
                        "2026-12-20T05:00:00Z",
                    ),
                    # Multi-host failover candidates: eligible on groq and cohere
                    (
                        "cloud_groq_openai_gpt_oss_120b",
                        "groq",
                        "synth-org/synth-dual-20b",
                        "synth-dual-20b",
                        6,
                        0.94,
                        "2026-12-21T01:00:00Z",
                    ),
                    (
                        "cloud_cohere_command_a_03_2025",
                        "cohere",
                        "synth-retired-dual-32b",
                        "synth-retired-dual-32b",
                        5,
                        0.92,
                        "2026-12-21T02:00:00Z",
                    ),
                    # Local unification across ollama + local_gpu -> total 5 samples, weighted 0.88
                    (
                        "local_ollama_qwen3_8_27b",
                        "ollama",
                        "synth-new-local:14b",
                        "synth-new-local-14b",
                        2,
                        1.0,
                        "2026-12-21T03:00:00Z",
                    ),
                    (
                        "local_ollama_qwen3_8_27b",
                        "local_gpu",
                        "synth-new-local:14b",
                        "synth-new-local-14b",
                        3,
                        0.8,
                        "2026-12-22T03:00:00Z",
                    ),
                ],
            )
            eligible, meta = query_warehouse_graduation_candidates(
                ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                local_tags=["synth-new-local:14b"],
            )
            self.assertEqual(meta["skipped_counts"]["already_cataloged_or_retired"], 5)
            by_pair = {(r["provider"], r["upstream_model"]): r for r in eligible}
            self.assertIn(("groq", "synth-org/synth-dual-20b"), by_pair)
            self.assertIn(("cohere", "synth-retired-dual-32b"), by_pair)
            self.assertIn(("local_gpu", "synth-new-local:14b"), by_pair)
            self.assertEqual(by_pair[("local_gpu", "synth-new-local:14b")]["sample_count"], 5)
            self.assertEqual(by_pair[("local_gpu", "synth-new-local:14b")]["pass_rate"], 0.88)

    def test_live_availability_watchlist_and_offline_fallback(self) -> None:
        tmp, ws = self._make_workspace()
        with tmp:
            db_path = ws / "eval_warehouse.sqlite"
            _seed_warehouse(
                db_path,
                [
                    (
                        "local_ollama_qwen3_8_27b",
                        "ollama",
                        "synth-installed:14b",
                        "synth-installed-14b",
                        6,
                        0.95,
                        "2026-12-21T01:00:00Z",
                    ),
                    (
                        "local_ollama_qwen3_8_27b",
                        "ollama",
                        "synth-ghost-legacy:latest",
                        "synth-ghost-legacy",
                        8,
                        0.98,
                        "2026-12-21T02:00:00Z",
                    ),
                    (
                        "cloud_groq_openai_gpt_oss_120b",
                        "groq",
                        "synth-cloud-active-70b",
                        "synth-cloud-active-70b",
                        6,
                        0.94,
                        "2026-12-21T03:00:00Z",
                    ),
                    (
                        "cloud_groq_openai_gpt_oss_120b",
                        "groq",
                        "synth-cloud-vanished-70b",
                        "synth-cloud-vanished-70b",
                        6,
                        0.99,
                        "2026-12-21T04:00:00Z",
                    ),
                    (
                        "cloud_google_gemini_3_5_flash_lite",
                        "google_gemini",
                        "models/synth-alpha-active-3",
                        "synth-alpha-active-3",
                        5,
                        0.92,
                        "2026-12-21T05:00:00Z",
                    ),
                    (
                        "cloud_groq_openai_gpt_oss_120b",
                        "groq",
                        "synth-outage-cooling-20b",
                        "synth-outage-cooling-20b",
                        7,
                        0.97,
                        "2026-12-21T06:00:00Z",
                    ),
                    (
                        "cloud_cohere_command_a_03_2025",
                        "cohere",
                        "synth-uncached-provider-12b",
                        "synth-uncached-provider-12b",
                        5,
                        0.91,
                        "2026-12-21T07:00:00Z",
                    ),
                ],
            )
            cache = {
                "version": 1,
                "providers": {
                    "groq|https://api.groq.com/openai/v1": {
                        "provider": "groq",
                        "reachable": True,
                        "discovered_models": ["synth-cloud-active-70b", "synth-outage-cooling-20b"],
                    },
                    "google_gemini|https://generativelanguage.googleapis.com/v1beta/openai": {
                        "provider": "google_gemini",
                        "reachable": True,
                        "discovered_models": ["models/synth-alpha-active-3"],
                    },
                },
            }
            watchlist = {
                "version": 1,
                "entries": {
                    "groq|synth-outage-cooling-20b": {
                        "provider": "groq",
                        "upstream_model": "synth-outage-cooling-20b",
                        "lifecycle_state": "temporarily_unavailable",
                        "next_probe_epoch": 9999999999.0,
                    }
                },
            }
            report = onboard_models_from_warehouse(
                workspace_root=ws,
                analytics_db_path=db_path,
                min_samples=3,
                min_pass_rate=0.85,
                local_tags=["synth-installed:14b"],
                provider_models_cache=cache,
                watchlist_state=watchlist,
                apply=False,
            )
            self.assertEqual(report["status"], "dry_run", report["errors"])
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(report["skipped_counts"]["not_currently_available"], 2)
            self.assertEqual(report["skipped_counts"]["watchlist_or_paused"], 1)
            graduated_upstreams = {c["upstream_model"] for c in report["candidates"]}
            self.assertEqual(
                graduated_upstreams,
                {
                    "synth-installed:14b",
                    "synth-cloud-active-70b",
                    "models/synth-alpha-active-3",
                    "synth-uncached-provider-12b",
                },
            )

            # Graceful fallback when Ollama is unreachable during offline non-test discovery
            fake_modules = {k: v for k, v in sys.modules.items() if k != "unittest"}
            with (
                patch.dict(sys.modules, fake_modules, clear=True),
                patch(
                    "adapters.onboarding_parts.model_onboard_availability.discover_local_runtime_models",
                    return_value={"any_reachable": False, "discovered_models": []},
                ),
            ):
                tags, checked = resolve_live_local_tags(ws, local_tags=None)
            self.assertIsNone(tags)
            self.assertFalse(checked)


class TestBearerFalsePositiveSlotIdsAndReadmePolish(unittest.TestCase):
    """Verify leaf-level secret scanning, clean slot IDs, and README beautification invariants."""

    def test_core_slots_staging_passes_while_real_bearer_secret_stays_blocked(self) -> None:
        core_doc = json.loads(
            Path("catalogs/models/01_core_slots.json").read_text(encoding="utf-8")
        )
        synth_local, is_local = synthesize_model_entry(
            ModelOnboardRequest(provider="local_gpu", upstream_model="synth-local-coder:14b"),
            core_doc["models"],
        )
        self.assertTrue(is_local)
        staged = {"models": [*core_doc["models"], synth_local]}
        self.assertEqual(
            validate_catalog_doc(
                staged, Path("catalogs/schemas/models.json"), "01_core_slots.json"
            ),
            [],
        )

        # Real bearer token inside any single string value remains strictly blocked
        real_looking_bearer = "Bearer " + "".join(["synthTok", "A" * 18])
        leaked = {
            "models": [*core_doc["models"], {**synth_local, "description": real_looking_bearer}]
        }
        self.assertIn("secret:bearer_token", scan_payload_sensitive_data(leaked, check_pii=True))
        leaked_errs = validate_catalog_doc(
            leaked, Path("catalogs/schemas/models.json"), "01_core_slots.json"
        )
        self.assertTrue(any("secret:bearer_token" in err for err in leaked_errs))

    def test_clean_slot_ids_collision_safety_and_non_truncating_summary(self) -> None:
        self.assertEqual(
            _derive_slot_id(
                ModelOnboardRequest(
                    provider="synth_orbit", upstream_model="models/orbit-3-flash-preview"
                ),
                is_local=False,
            ),
            "cloud_synth_orbit_orbit_3_flash_preview",
        )
        self.assertEqual(
            _derive_slot_id(
                ModelOnboardRequest(provider="local_gpu", upstream_model="local/synth-coder:14b"),
                is_local=True,
                adapter_type="ollama",
            ),
            "local_ollama_synth_coder_14b",
        )
        self.assertEqual(
            _derive_slot_id(
                ModelOnboardRequest(
                    provider="synth_apex", upstream_model="synth/pulse-12b-instruct"
                ),
                is_local=False,
            ),
            "cloud_synth_apex_pulse_12b_instruct",
        )

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            shutil.copytree(Path("catalogs"), ws / "catalogs")
            preview, _staged, errs = stage_batch_candidates(
                ws,
                [
                    {
                        "provider": "google_gemini",
                        "upstream_model": "models/synth-long-variant-alpha-preview",
                        "canonical_lineage": "synth-long-variant-alpha",
                        "sample_count": 6,
                        "pass_rate": 0.95,
                    },
                    {
                        "provider": "google_gemini",
                        "upstream_model": "models/synth-long-variant-beta-preview",
                        "canonical_lineage": "synth-long-variant-beta",
                        "sample_count": 5,
                        "pass_rate": 0.92,
                    },
                    {
                        "provider": "groq",
                        "upstream_model": "synth-org/synth-dup-8b",
                        "canonical_lineage": "synth-dup-8b",
                        "sample_count": 5,
                        "pass_rate": 0.91,
                    },
                    {
                        "provider": "groq",
                        "upstream_model": "synth_org/synth_dup_8b",
                        "canonical_lineage": "synth-dup-8b-alt",
                        "sample_count": 4,
                        "pass_rate": 0.9,
                    },
                ],
                existing_models=[],
                secret_backend="bitwarden",
            )
            self.assertEqual(errs, [])
            slot_ids = [row["slot_id"] for row in preview]
            self.assertEqual(len(slot_ids), len(set(slot_ids)))
            summary = format_warehouse_onboard_summary(
                {
                    "status": "dry_run",
                    "mode": "from_warehouse",
                    "catalogs_mutated": False,
                    "min_samples": 3,
                    "min_pass_rate": 0.85,
                    "candidates": preview,
                    "skipped_counts": {"not_currently_available": 2, "watchlist_or_paused": 1},
                }
            )
            for sid in slot_ids:
                self.assertIn(sid, summary)
            self.assertIn("not_currently_available=2", summary)
            self.assertEqual(negative_framing_detector(summary), [])
            self.assertEqual(stateful_drift_detector(summary), [])

    def test_readme_front_page_polish_invariants(self) -> None:
        readme = Path("README.md").read_text(encoding="utf-8")
        for expected in (
            "img.shields.io/badge/License-Apache--2.0",
            "img.shields.io/badge/Python-3.11",
            "actions/workflows/gates.yml/badge.svg",
            "codecov.io/gh/markprovenzano/mprovenAI",
            "Release-v0.1.0",
            "markprovenzano/zero-token-gates",
            "markprovenzano/paired-canary-bench",
            "```mermaid",
            "flowchart LR",
            STATUS_START_MARKER,
            STATUS_END_MARKER,
            "python -m adapters.cli doctor",
            "python -m adapters.cli check",
            "python -m adapters.cli discover-trending",
            "python -m adapters.cli scout-oss",
            "python -m adapters.cli onboard-model --from-warehouse",
            "python -m adapters.cli build",
            "python -m adapters.cli maintain",
            "python -m adapters.cli triage",
        ):
            self.assertIn(expected, readme)
        self.assertEqual(negative_framing_detector(readme), [])
        self.assertEqual(stateful_drift_detector(readme), [])


if __name__ == "__main__":
    unittest.main()
