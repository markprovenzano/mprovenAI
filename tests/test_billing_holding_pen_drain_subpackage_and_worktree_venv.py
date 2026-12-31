"""Anti-mock behavioral proofs for Issues #207 and #210."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.analytics_parts.ddl import TABLE_DDL, VIEW_DDL
from adapters.cli import build_unified_cli_parser, doctor_argv
from adapters.eval_parts.modality import classify_model_modality, is_chat_capable_model
from adapters.eval_parts.scoreboard import derive_actionable_recommendations
from adapters.model_check_parts.doctor_summary import format_doctor_summary
from adapters.onboarding_parts.model_onboard_warehouse import read_warehouse_dossier_rows
from adapters.onboarding_parts.provider_cache import save_provider_models_cache
from adapters.quota_engine import (
    DiscoveryFunnelState,
    build_default_drain_job_runner,
    build_drain_plan,
    collect_drain_discovery_candidates,
    execute_drain_waves,
    run_drain_session,
)
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.clock_resets import to_iso_utc
from adapters.quota_engine.drain.modes import format_drain_plan, format_morning_brief_markdown
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.report import build_quota_report_payload, format_quota_table
from adapters.quota_engine.sqlite_store import RuntimeStateStore, blank_window_row
from adapters.quota_parts.governor import QuotaGovernor
from scripts import quiet_checks

from mprovenAI.harness.catalog_hygiene import validate_live_wiring_contracts
from mprovenAI.harness.code_checks import dev_preflight_check

_GROQ_EP = "https://api.groq.com/openai/v1"
_ZAI_EP = "https://open.bigmodel.cn/api/paas/v4"
_WIRING_FILES = (
    "adapters/quota.py",
    "adapters/quota_parts/admission.py",
    "adapters/quota_parts/compute_cloud_bench.py",
    "adapters/quota_parts/compute_cloud_scoring.py",
    "adapters/quota_parts/compute_cloud_signals.py",
    "adapters/quota_parts/integration.py",
    "adapters/quota_parts/slot_faults.py",
    "adapters/quota_parts/state.py",
    "adapters/quota_engine/compat_bridge.py",
    "adapters/quota_engine/drain/modes.py",
    "adapters/quota_engine/drain/planner.py",
    "adapters/quota_engine/drain/runner.py",
    "adapters/transport_parts/invoke_flow.py",
    "adapters/onboarding_parts/watchlist_probe.py",
)


def _synth_slot(
    sid: str,
    prov: str,
    ep: str,
    upstream: str,
    *,
    status: str = "active",
) -> dict[str, Any]:
    return {
        "model_id": sid,
        "slot_kind": "concrete",
        "adapter_type": "openai_compatible",
        "provider": prov,
        "endpoint_url": ep,
        "upstream_model": upstream,
        "api_path": "/chat/completions",
        "max_output_tokens": 2048,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "privacy_tier": "cloud_zero_retention",
        "status": status,
    }


class TestBillingHoldingPenDrainSubpackageAndWorktreeVenv(unittest.TestCase):
    """Verify billing-gated holding pen, scoreboard guard, drain split, and worktree preflight."""

    def _mem_engine(self, now: datetime) -> UnifiedQuotaEngine:
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(),
            store=RuntimeStateStore(db_path=":memory:"),
            clock=lambda: now,
        )
        self.addCleanup(eng.store.close)
        return eng

    def _seed_tier_unavailable(
        self, eng: UnifiedQuotaEngine, provider: str, model: str, now: datetime
    ) -> None:
        row = blank_window_row(
            provider, "model", model, "tier_access", limit=0, now_iso=to_iso_utc(now) or ""
        )
        row["tier_unavailable"] = True
        eng.store.upsert_window(row)

    def test_proof1_billing_gated_holding_pen_drain_and_unlock(self) -> None:
        now = datetime(2026, 12, 30, 14, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        zai_slot = _synth_slot("synth_zai_gated", "zai", _ZAI_EP, "synth_zai_chat")
        groq_slot = _synth_slot("synth_groq_open", "groq", _GROQ_EP, "synth_groq_chat")
        models = {"models": [zai_slot, groq_slot]}

        self._seed_tier_unavailable(eng, "zai", "synth_zai_chat", now)
        self._seed_tier_unavailable(eng, "openrouter", "synth_or_gated", now)

        zai_quota = eng.catalog.resolve("zai", "synth_zai_chat")
        self.assertTrue(eng.is_tier_unavailable(zai_quota))
        self.assertFalse(eng.is_tier_unavailable(eng.catalog.resolve("groq", "synth_groq_chat")))

        plan = build_drain_plan(
            eng,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=12),
            include_discovered_candidates=False,
        )
        planned_models = {
            r["upstream_model"]
            for r in (*plan["expiring_first_wave"], *plan["standard_cloud_wave"])
        }
        self.assertNotIn("synth_zai_chat", planned_models)
        self.assertIn("synth_groq_chat", planned_models)
        self.assertNotIn("synth_zai_chat", format_drain_plan({"budget_plan": plan}))
        self.assertNotIn("synth_zai_chat", format_morning_brief_markdown({"budget_plan": plan}))

        # Unlock strictly for zai restores zai to open/plannable while leaving openrouter parked.
        unlock_res = eng.clear_provider_tier_unavailable("zai")
        self.assertEqual(unlock_res["provider"], "zai")
        self.assertGreaterEqual(unlock_res["cleared_rows"], 1)
        self.assertFalse(unlock_res["catalogs_mutated"])
        self.assertFalse(eng.is_tier_unavailable(zai_quota))
        self.assertTrue(eng.check_admission(zai_slot, now=now).admitted)
        self.assertTrue(
            eng.is_tier_unavailable(eng.catalog.resolve("openrouter", "synth_or_gated"))
        )

        plan_after = build_drain_plan(
            eng,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=12),
            include_discovered_candidates=False,
        )
        after_models = {
            r["upstream_model"]
            for r in (*plan_after["expiring_first_wave"], *plan_after["standard_cloud_wave"])
        }
        self.assertIn("synth_zai_chat", after_models)

    def test_proof1b_doctor_quota_collapse_expand_and_cli_flags(self) -> None:
        now = datetime(2026, 12, 30, 14, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        zai_slot = _synth_slot("synth_zai_gated", "zai", _ZAI_EP, "synth_zai_chat")
        groq_slot = _synth_slot("synth_groq_open", "groq", _GROQ_EP, "synth_groq_chat")
        models = {"models": [zai_slot, groq_slot]}
        self._seed_tier_unavailable(eng, "zai", "synth_zai_chat", now)
        self._seed_tier_unavailable(eng, "openrouter", "synth_or_gated", now)

        payload = build_quota_report_payload(eng, models, now=now, local_tz=UTC)
        self.assertEqual(payload["billing_gated"]["count"], 2)
        default_tbl = format_quota_table(payload)
        self.assertNotIn("synth_zai_chat", default_tbl)
        self.assertIn("Billing-gated (tier_unavailable): 2 parked", default_tbl)
        self.assertIn("zai=1", default_tbl)
        self.assertIn("--show-billing-gated", default_tbl)

        expanded_tbl = format_quota_table(payload, show_billing_gated=True)
        self.assertIn("synth_zai_chat", expanded_tbl)
        self.assertIn("tier_unavailable", expanded_tbl)
        self.assertNotIn("pass --show-billing-gated", expanded_tbl)

        args = build_unified_cli_parser().parse_args(
            ["doctor", "--quota", "--show-billing-gated", "--unlock-billing-provider", "zai"]
        )
        d_argv = doctor_argv(args)
        self.assertIn("--show-billing-gated", d_argv)
        self.assertIn("--unlock-billing-provider", d_argv)
        self.assertIn("zai", d_argv)
        card_default = format_doctor_summary(
            {"status": "ready", "quota_engine": payload}, show_quota=True
        )
        self.assertNotIn("synth_zai_chat", card_default)
        card_expanded = format_doctor_summary(
            {"status": "ready", "quota_engine": payload}, show_quota=True, show_billing_gated=True
        )
        self.assertIn("synth_zai_chat", card_expanded)

    def test_proof2_scoreboard_guard_blocks_promote_candidate_for_zero_sample_or_zero_pass(
        self,
    ) -> None:
        rl_only = {
            "by_slot": {
                "synth_rl_slot": {
                    "runs": 2,
                    "capability_runs": 0,
                    "pass_rate": 0.0,
                    "verdict_compliance_rate": 0.0,
                    "median_latency_ms": 0.0,
                    "infra_fault_runs": 2,
                    "rate_limit_hits": 2,
                    "skipped_cooling_runs": 0,
                }
            }
        }
        recs_rl = derive_actionable_recommendations(rl_only)
        self.assertGreaterEqual(len(recs_rl), 3)
        self.assertFalse(any("[PROMOTE_CANDIDATE]" in line for line in recs_rl))

        cooling_only = {
            "by_slot": {
                "synth_cool_slot": {
                    "runs": 1,
                    "capability_runs": 0,
                    "pass_rate": 0.0,
                    "median_latency_ms": None,
                    "skipped_cooling_runs": 1,
                }
            }
        }
        self.assertFalse(
            any(
                "[PROMOTE_CANDIDATE]" in line
                for line in derive_actionable_recommendations(cooling_only)
            )
        )

        zero_pass = {
            "by_slot": {
                "synth_fail_slot": {
                    "runs": 2,
                    "capability_runs": 2,
                    "pass_rate": 0.0,
                    "verdict_compliance_rate": 0.0,
                    "median_latency_ms": 400.0,
                }
            }
        }
        self.assertFalse(
            any(
                "[PROMOTE_CANDIDATE]" in line
                for line in derive_actionable_recommendations(zero_pass)
            )
        )

        no_latency = {
            "by_slot": {
                "synth_nolat_slot": {
                    "runs": 2,
                    "capability_runs": 2,
                    "pass_rate": 1.0,
                    "verdict_compliance_rate": 1.0,
                    "median_latency_ms": None,
                }
            }
        }
        self.assertFalse(
            any(
                "[PROMOTE_CANDIDATE]" in line
                for line in derive_actionable_recommendations(no_latency)
            )
        )
        self.assertFalse(
            any(
                "[PROMOTE_CANDIDATE]" in line
                for line in derive_actionable_recommendations({"by_slot": {}})
            )
        )

    def test_proof3_paused_catalog_exclusion_and_non_chat_modality_deferral(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        active_slot = _synth_slot("synth_groq_active", "groq", _GROQ_EP, "synth_active_chat")
        paused_slot = _synth_slot(
            "synth_groq_paused", "groq", _GROQ_EP, "synth_org/synth-paused-flash", status="paused"
        )
        models = {"models": [active_slot, paused_slot]}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "provider_models_cache.json"
            ret_path = root / "models_retired.json"
            ret_path.write_text(json.dumps({"retired_models": []}), encoding="utf-8")
            save_provider_models_cache(
                cache_path,
                {
                    "version": 1,
                    "ttl_seconds": 86400,
                    "providers": {
                        f"groq|{_GROQ_EP}": {
                            "provider": "groq",
                            "endpoint_url": _GROQ_EP,
                            "reachable": True,
                            "discovered_models": [
                                "synth_active_chat",
                                "synth_org/synth-paused-flash",
                                "synth_org/nvclip-vit-large",
                                "synth_org/distilbert-sst-2-int8",
                                "synth_org/synth-truly-untested-chat",
                            ],
                        }
                    },
                },
            )
            plan = build_drain_plan(
                eng,
                models,
                mode="calibrate",
                started_at_utc=now,
                ends_at_utc=now + timedelta(hours=6),
                provider_cache_path=cache_path,
                retired_models_path=ret_path,
            )
            disc_models = {
                r["upstream_model"]
                for r in (*plan["expiring_first_wave"], *plan["standard_cloud_wave"])
                if r.get("is_discovered_candidate")
            }
            self.assertNotIn("synth_org/synth-paused-flash", disc_models)
            self.assertNotIn("synth_org/nvclip-vit-large", disc_models)
            self.assertNotIn("synth_org/distilbert-sst-2-int8", disc_models)
            self.assertEqual(disc_models, {"synth_org/synth-truly-untested-chat"})

        # Verify direct modality classification on live catalog and fallback patterns.
        for model_name in (
            "synth/nvclip-vit-v1",
            "synth/distilbert-sst-2-int8",
            "synth/sentiment-sst-2",
        ):
            self.assertNotEqual(
                classify_model_modality(model_name, catalogs_dir=Path("catalogs")), "chat"
            )
            self.assertFalse(is_chat_capable_model(model_name, catalogs_dir=Path("catalogs")))
            self.assertNotEqual(
                classify_model_modality(model_name, catalogs_dir=Path("nonexistent")), "chat"
            )

    def test_proof4_live_wiring_subpackage_parity_and_public_helpers(self) -> None:
        self.assertEqual(validate_live_wiring_contracts(Path(".")), [])
        qe_non_init = [
            p.name for p in Path("adapters/quota_engine").glob("*.py") if p.name != "__init__.py"
        ]
        drain_non_init = [
            p.name
            for p in Path("adapters/quota_engine/drain").glob("*.py")
            if p.name != "__init__.py"
        ]
        self.assertLessEqual(len(qe_non_init), 10)
        self.assertGreaterEqual(len(drain_non_init), 5)
        self.assertTrue(
            all(
                callable(sym)
                for sym in (
                    DiscoveryFunnelState,
                    build_default_drain_job_runner,
                    build_drain_plan,
                    collect_drain_discovery_candidates,
                    execute_drain_waves,
                    run_drain_session,
                )
            )
        )

        # Public QuotaGovernor.state_path property and read_warehouse_dossier_rows helper.
        gov = QuotaGovernor(None, state_path=None)
        self.assertIsNone(gov.state_path)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "warehouse.sqlite"
            conn = sqlite3.connect(db_path)
            try:
                for stmt in (*TABLE_DDL, *VIEW_DDL):
                    conn.execute(stmt)
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(read_warehouse_dossier_rows(db_path), [])

            for rel in _WIRING_FILES:
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(rel), dst)
            self.assertEqual(validate_live_wiring_contracts(root), [])
            dp = root / "adapters/quota_engine/drain/planner.py"
            dp.write_text(
                dp.read_text(encoding="utf-8") + "\ndef _single_pass_hack(): pass\n",
                encoding="utf-8",
            )
            self.assertIn(
                "single-pass drain bypass", "\n".join(validate_live_wiring_contracts(root))
            )

    def test_proof5_worktree_venv_preflight_and_quiet_checks_path_injection(self) -> None:
        clean_env = {"PYTHONUTF8": "1", "PYTHONPATH": "src"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_repo = root / "main_repo"
            scripts_dir = main_repo / ".venv" / "Scripts"
            scripts_dir.mkdir(parents=True)
            ext_py = scripts_dir / "python.exe"
            ext_pc = scripts_dir / "pre-commit.exe"
            ext_py.write_text("", encoding="utf-8")
            ext_pc.write_text("", encoding="utf-8")
            (main_repo / ".venv" / "pyvenv.cfg").write_text(
                "home = C:/Python313\n", encoding="utf-8"
            )

            # Linked worktree pointing to main_repo/.git/worktrees/wt1 without a local .venv.
            wt_git = main_repo / ".git" / "worktrees" / "wt1"
            wt_git.mkdir(parents=True)
            (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
            wt_dir = root / "wt1"
            wt_dir.mkdir()
            (wt_dir / ".git").write_text(f"gitdir: {wt_git.as_posix()}\n", encoding="utf-8")

            # Passes cleanly when invoked with external venv interpreter + sibling pre-commit.
            self.assertEqual(
                dev_preflight_check(
                    wt_dir,
                    env=clean_env,
                    executable=str(ext_py),
                    which_fn=lambda _name: None,
                ),
                [],
            )
            # Standalone temp worktree without .git passes with external venv + pre-commit.
            bare_wt = root / "bare_wt"
            bare_wt.mkdir()
            self.assertEqual(
                dev_preflight_check(
                    bare_wt,
                    env=clean_env,
                    executable=str(ext_py),
                    which_fn=lambda _name: None,
                ),
                [],
            )
            # Global non-venv interpreter is still flagged in both worktree and bare dir.
            global_hits_wt = dev_preflight_check(
                wt_dir,
                env=clean_env,
                executable="C:/Python313/python.exe",
                which_fn=lambda _name: None,
            )
            self.assertTrue(any("outside .venv" in h for h in global_hits_wt))
            global_hits_bare = dev_preflight_check(
                bare_wt,
                env=clean_env,
                executable="/usr/bin/python3",
                which_fn=lambda _name: None,
            )
            self.assertTrue(any(".venv missing" in h for h in global_hits_bare))

            # quiet_checks resolves common-dir .venv Python and prepends its parent to PATH.
            resolved = quiet_checks.resolve_python_executable(wt_dir)
            self.assertEqual(Path(resolved).resolve(), ext_py.resolve())
            env = quiet_checks.build_check_env(
                wt_dir, base_env={"PATH": "C:/Windows/System32"}, python_exe=str(ext_py)
            )
            first_path = env["PATH"].split(os.pathsep)[0]
            self.assertEqual(Path(first_path).resolve(), ext_py.parent.resolve())


if __name__ == "__main__":
    unittest.main()
