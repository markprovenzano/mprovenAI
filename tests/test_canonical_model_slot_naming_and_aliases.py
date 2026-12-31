"""Synthetic regressions for canonical model-slot naming, alias continuity, and drain fixes."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.analytics_parts.normalize import load_model_slot_index, normalize_event
from adapters.cli import run_unified_cli
from adapters.model_check_parts.routing_signals import (
    cooled_slot_ids,
    index_feedback_slots,
    order_candidates,
    quarantined_slot_ids,
)
from adapters.onboarding_parts.model_onboard_exclusions import build_catalog_exclusion_index
from adapters.onboarding_parts.model_onboard_synth import (
    ModelOnboardRequest,
    synthesize_model_entry,
)
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.drain.modes import select_eligible_drain_models
from adapters.quota_engine.drain.planner import build_drain_plan
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.quota_parts.buckets import derive_bucket_key
from adapters.quota_parts.compute_cloud_signals import (
    merge_empirical_slot_signals,
    warehouse_signals,
)
from adapters.quota_parts.slot_faults import slot_fault_key

from mprovenAI.harness.catalog_hygiene import (
    validate_catalog_normalization,
    validate_provider_quota_control_plane,
)
from mprovenAI.harness.code_checks import (
    build_legacy_slot_alias_map,
    canonical_model_slot_naming_check,
    derive_canonical_model_slot_id,
)


def _write_synth_models(root: Path, models: list[dict[str, Any]]) -> None:
    (root / "catalogs").mkdir(parents=True, exist_ok=True)
    (root / "catalogs" / "models.json").write_text(json.dumps({"models": models}), encoding="utf-8")


def _synth_slot(model_id: str, **extra: Any) -> dict[str, Any]:
    loc = extra.get("privacy_tier") == "local_only"
    base: dict[str, Any] = {
        "model_id": model_id,
        "slot_kind": "concrete",
        "provider": "groq",
        "adapter_type": "ollama" if loc else "openai_compatible",
        "endpoint_url": "http://localhost:11434/v1" if loc else "https://api.example.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-70b",
        "privacy_tier": "local_only" if loc else "cloud_zero_retention",
        "tier": "local" if loc else "balanced",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "status": "active",
    }
    return {**base, **extra}


def _seed_synth_warehouse(db_path: Path, rows: list[tuple[Any, ...]]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        cols = (
            "slot_id TEXT, upstream_model TEXT, pass_rate REAL, "
            "p50_latency_ms REAL, trial_count INTEGER"
        )
        conn.execute(f"CREATE TABLE v_model_behavior_dossier ({cols})")
        conn.executemany("INSERT INTO v_model_behavior_dossier VALUES (?, ?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


class CanonicalModelSlotNamingAndAliasesTests(unittest.TestCase):
    def test_derive_canonical_slot_id_grammar_and_token_mapping(self) -> None:
        cases: list[tuple[str, str, dict[str, Any], str]] = [
            ("google_gemini", "models/synth-m-3.1-lite", {}, "cloud_google_synth_m_3_1_lite"),
            ("google_gemini", "google/synth-a-4-31b-it", {}, "cloud_google_synth_a_4_31b_it"),
            ("nvidia_nim", "nvidia/synth-super-120b", {}, "cloud_nvidia_nim_synth_super_120b"),
            ("nvidia_nim", "synthorgai/synthorg-m3.1", {}, "cloud_nvidia_nim_synthorg_m3_1"),
            (
                "cloudflare_workers_ai",
                "@cf/synth/m-70b-fast",
                {},
                "cloud_cloudflare_synth_m_70b_fast",
            ),
            ("mistral", "mistral-synth-latest", {}, "cloud_mistral_mistral_synth_latest"),
            (
                "local_gpu",
                "synth-c:27b:latest",
                {"adapter_type": "ollama"},
                "local_ollama_synth_c_27b",
            ),
            ("local_gpu", "synth-c:7b", {"adapter_type": "vllm"}, "local_vllm_synth_c_7b"),
        ]
        for prov, upstream, kw, expected in cases:
            self.assertEqual(derive_canonical_model_slot_id(prov, upstream, **kw), expected)

    def test_gate_rejects_invalid_suffixes_prefixes_kinds_and_alias_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synth_models(
                root,
                [
                    _synth_slot("cloud_groq_fast", provider="groq"),
                    _synth_slot(
                        "mod-synth-loc",
                        provider="ollama",
                        upstream_model="synth-1.5",
                        privacy_tier="local_only",
                    ),
                    _synth_slot(
                        "synth_tpl", provider="litellm", upstream_model=None, slot_kind="concrete"
                    ),
                    _synth_slot(
                        "cloud_openrouter_x",
                        provider="openrouter",
                        upstream_model="openrouter/free",
                        slot_kind="concrete",
                    ),
                    _synth_slot(
                        "cloud_cohere_synth_b",
                        provider="cohere",
                        upstream_model="synth-b",
                        legacy_slot_ids=["synth_dup", "cloud_groq_fast"],
                    ),
                    _synth_slot(
                        "cloud_zai_synth_g",
                        provider="zai",
                        upstream_model="synth-g",
                        legacy_slot_ids=["synth_dup"],
                    ),
                ],
            )
            joined = "\n".join(canonical_model_slot_naming_check(root))
            for needle in (
                "generic suffix '_fast'",
                "legacy prefix 'mod-'",
                "slot_kind='template'",
                "slot_kind='meta_router'",
                "collides with cataloged model_id",
                "collides with slot",
            ):
                self.assertIn(needle, joined)

    def test_live_catalogs_pass_naming_quota_and_normalization_gates(self) -> None:
        base = Path(".")
        self.assertEqual(canonical_model_slot_naming_check(base), [])
        self.assertEqual(validate_provider_quota_control_plane(base), [])
        self.assertEqual(validate_catalog_normalization(base), [])

    def test_synth_onboarding_derives_canonical_id_and_concrete_kind(self) -> None:
        existing = [
            _synth_slot(
                "local_ollama_synth_b_27b",
                provider="local_gpu",
                upstream_model="synth-b:27b",
                privacy_tier="local_only",
            )
        ]
        req = ModelOnboardRequest(provider="google_gemini", upstream_model="models/synth-flash-4")
        entry, is_local = synthesize_model_entry(req, existing)
        self.assertFalse(is_local)
        self.assertEqual(entry["model_id"], "cloud_google_synth_flash_4")
        self.assertEqual(entry["slot_kind"], "concrete")
        self.assertEqual(entry["fallback_chain"], ["local_ollama_synth_b_27b"])

    def test_legacy_alias_continuity_across_normalize_signals_routing_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid, lid = "cloud_groq_synth_org_synth_alpha_70b", "synth_legacy_groq_fast"
            entry = _synth_slot(cid, provider="groq", legacy_slot_ids=[lid])
            _write_synth_models(root, [entry])
            alias_map = build_legacy_slot_alias_map([entry])
            self.assertEqual(alias_map, {lid: cid})

            idx = load_model_slot_index(root / "catalogs")
            norm = normalize_event(
                {
                    "selected_model_id": lid,
                    "status": "ok",
                    "passed": True,
                    "checker_evaluation": {"checker_model_id": lid},
                },
                model_slot_index=idx,
            )
            self.assertEqual((norm["slot_id"], norm["reviewer_slot_id"]), (cid, cid))

            db_path = root / "synth_warehouse.sqlite"
            _seed_synth_warehouse(
                db_path,
                [
                    (lid, "synth-org/synth-alpha-70b", 0.8, 900.0, 5),
                    (cid, "synth-org/synth-alpha-70b", 1.0, 850.0, 5),
                ],
            )
            wh = warehouse_signals(db_path, slot_alias_map=alias_map)
            merged = merge_empirical_slot_signals(
                {"slot_outcomes": {lid: {"pass_rate": 0.9, "requests": 2}}},
                models_by_id={cid: entry},
                warehouse=wh,
            )
            self.assertEqual(merged[cid]["sample_count"], 10)
            self.assertAlmostEqual(merged[cid]["pass_rate"], 0.9, places=4)

            fb = {
                "slot_outcomes": {lid: {"pass_rate": 0.95, "requests": 4}},
                "quarantined_slots": [lid],
            }
            self.assertIn(cid, index_feedback_slots(fb, models=[entry]))
            self.assertIn(cid, quarantined_slot_ids(fb, models=[entry]))
            self.assertEqual(
                order_candidates(
                    [cid],
                    {"slot_outcomes": {lid: {"pass_rate": 0.95, "requests": 4}}},
                    set(),
                    None,
                    models=[entry],
                ),
                [cid],
            )
            bkt = derive_bucket_key(
                provider=entry["provider"],
                endpoint_url=entry["endpoint_url"],
                secret_ref=None,
                quota_bucket_key=None,
            )
            cooled = cooled_slot_ids(
                {"slot_cooldowns": {slot_fault_key(bkt, lid): {"cooldown_until": 9999}}},
                [entry],
                now=100.0,
            )
            self.assertEqual(cooled, {cid})

            exclusions = build_catalog_exclusion_index(root)
            self.assertTrue(exclusions.is_excluded("groq", lid))
            self.assertTrue(exclusions.is_excluded("groq", "synth-org/synth-alpha-70b"))

    def test_drain_excludes_templates_and_protects_non_expiring_scarce_models(self) -> None:
        synth_models = {
            "models": [
                _synth_slot(
                    "synth_tpl_cloud", provider="litellm", upstream_model=None, slot_kind="template"
                ),
                _synth_slot(
                    "synth_tpl_loc",
                    provider="local_gpu",
                    upstream_model=None,
                    slot_kind="template",
                    adapter_type="vllm",
                    privacy_tier="local_only",
                ),
                _synth_slot(
                    "synth_scarce_pac", provider="google_gemini", upstream_model="synth-s20"
                ),
                _synth_slot("synth_scarce_utc", provider="openrouter", upstream_model="synth-s50"),
                _synth_slot("synth_high_rpd", provider="groq", upstream_model="synth-h1000"),
            ]
        }
        eligible_ids = {
            m["model_id"] for m in select_eligible_drain_models(synth_models, max_cost=0.0)
        }
        self.assertNotIn("synth_tpl_cloud", eligible_ids)
        self.assertNotIn("synth_tpl_loc", eligible_ids)

        cat = load_provider_quotas_catalog(Path("catalogs/provider_quotas.json"))
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        now = datetime(2026, 1, 16, 4, 0, 0, tzinfo=UTC)
        engine = UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: now)
        plan = build_drain_plan(
            engine,
            synth_models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=8),
            wake_buffer_minutes=15,
        )
        self.assertIn("synth_scarce_pac", {r["slot_id"] for r in plan["expiring_first_wave"]})
        wave2_by_id = {r["slot_id"]: r for r in plan["standard_cloud_wave"]}
        self.assertEqual(wave2_by_id["synth_scarce_utc"]["pacing_layer"], "activation_bootstrap")
        self.assertEqual(wave2_by_id["synth_scarce_utc"]["session_budget_cap"], 3)
        self.assertIn("synth_high_rpd", wave2_by_id)
        work_plan = build_drain_plan(
            engine,
            synth_models,
            mode="work",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=8),
            wake_buffer_minutes=15,
        )
        self.assertNotIn(
            "synth_scarce_utc", {r["slot_id"] for r in work_plan["standard_cloud_wave"]}
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_unified_cli(
                [
                    "drain",
                    "--for",
                    "8h",
                    "--mode",
                    "calibrate",
                    "--dry-run",
                    "--no-prompt",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        cli_plan = json.loads(buf.getvalue())["budget_plan"]
        lanes = [
            *cli_plan["expiring_first_wave"],
            *cli_plan["standard_cloud_wave"],
            *cli_plan["local_lanes"],
        ]
        self.assertTrue(
            all(r["provider"] not in {"litellm", "openai_compatible_cloud"} for r in lanes)
        )
        self.assertTrue(
            all(
                (not item.get("is_scarce_rpd"))
                or (
                    item.get("pacing_layer") in {"activation_bootstrap", "reset_proportional"}
                    and isinstance(item.get("session_budget_cap"), int)
                    and item["session_budget_cap"] > 0
                )
                for item in cli_plan["standard_cloud_wave"]
            )
        )


if __name__ == "__main__":
    unittest.main()
