"""End-to-end regressions for Single Quota Authority, token clamping, drain expiry, and funnel."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.contracts import AdapterTransportError, build_model_request_from_catalog
from adapters.onboarding_parts.model_watchlist import save_model_watchlist
from adapters.onboarding_parts.provider_cache import save_provider_models_cache
from adapters.quota import (
    DEFAULT_QUOTA_STATE_PATH,
    peek_slot_cooldown_detail,
    reset_shared_governor,
    run_governed_http,
    shared_governor,
)
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.clock_resets import to_iso_utc
from adapters.quota_engine.compat_bridge import reset_shared_quota_engine
from adapters.quota_engine.drain_planner import build_drain_plan, run_drain_session
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore, blank_window_row
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.compute_cloud_bench import attach_compute_cloud_doctor_report
from adapters.quota_parts.state import persist_governor_state
from adapters.transport import GenericCatalogModelAdapter
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.catalog_hygiene import validate_live_wiring_contracts

_GROQ_EP = "https://api.groq.com/openai/v1"
_GEM_EP = "https://generativelanguage.googleapis.com/v1beta/openai"
_LOCAL_EP = "http://localhost:11434/v1"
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
    "adapters/quota_engine/drain_planner.py",
    "adapters/quota_engine/drain_runner.py",
    "adapters/transport_parts/invoke_flow.py",
    "adapters/onboarding_parts/watchlist_probe.py",
)


def _synth_slot(
    sid: str,
    prov: str,
    ep: str,
    upstream: str,
    *,
    max_output_tokens: int = 2048,
) -> dict[str, Any]:
    return {
        "model_id": sid,
        "slot_kind": "concrete",
        "adapter_type": "openai_compatible",
        "provider": prov,
        "endpoint_url": ep,
        "upstream_model": upstream,
        "api_path": "/chat/completions",
        "max_output_tokens": max_output_tokens,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "privacy_tier": "local_only" if prov == "local_gpu" else "cloud_zero_retention",
        "status": "active",
    }


def _ok_chat_json() -> str:
    return json.dumps(
        {
            "choices": [{"message": {"content": json.dumps({"phase_delta": "ok"})}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 30, "total_tokens": 50},
        }
    )


class TestSingleQuotaAuthorityClampingAndDiscoveryDrain(unittest.TestCase):
    """Prove Single Quota Authority, dynamic token clamping, drain expiry, Ctrl+C, and funnel."""

    def _reset_shared(self) -> None:
        reset_shared_governor(None)
        reset_shared_quota_engine(None)

    def setUp(self) -> None:
        self._reset_shared()
        self.addCleanup(self._reset_shared)

    def _mem_engine(self, clock_fn: Any) -> UnifiedQuotaEngine:
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(),
            store=RuntimeStateStore(db_path=":memory:"),
            clock=clock_fn,
        )
        self.addCleanup(eng.store.close)
        return eng

    def test_single_quota_authority_zero_legacy_json_writes_and_no_split_brain(self) -> None:
        now = datetime(2026, 12, 30, 16, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(lambda: now)
        reset_shared_quota_engine(eng)
        gov = shared_governor()
        self.assertIsNone(gov._state_path)  # noqa: SLF001

        # Guard blocks accidental writes to retired DEFAULT_QUOTA_STATE_PATH.
        existed_before = DEFAULT_QUOTA_STATE_PATH.exists()
        before_mtime = DEFAULT_QUOTA_STATE_PATH.stat().st_mtime if existed_before else None
        persist_governor_state(DEFAULT_QUOTA_STATE_PATH, {}, gov._pools, gov._slots)  # noqa: SLF001
        self.assertEqual(DEFAULT_QUOTA_STATE_PATH.exists(), existed_before)
        if existed_before:
            self.assertEqual(DEFAULT_QUOTA_STATE_PATH.stat().st_mtime, before_mtime)

        slot = _synth_slot("synth_groq_auth", "groq", _GROQ_EP, "synth_groq_auth_m")
        req = build_model_request_from_catalog(slot, {"phase": "INIT"})
        hdrs = {
            "x-ratelimit-limit-requests": "100",
            "x-ratelimit-remaining-requests": "90",
            "x-ratelimit-reset-requests": "2h",
        }
        body = "Request too large on output tokens per minute (OTPM): Limit 1000, Requested 1743"
        run_governed_http(req, lambda: HttpTransportResponse(429, body, hdrs, 12))

        # Cooldown exists ONLY in UnifiedQuotaEngine, zero cooldowns in legacy QuotaGovernor.
        self.assertEqual(gov.status()["slot_cooldowns"], [])
        self.assertTrue(all(b["cooldown_seconds"] == 0.0 for b in gov.status()["buckets"]))
        rem, key, scope = peek_slot_cooldown_detail(slot)
        self.assertGreater(rem, 0.0)
        self.assertLessEqual(rem, 60.0)
        self.assertEqual((scope, "tpm" in key), ("model", True))

        # TelemetryAdmissionController evaluates UnifiedQuotaEngine first and blocks.
        ctrl = TelemetryAdmissionController(governor=gov, quota_engine=eng, clock=now.timestamp)
        dec = ctrl.admit(slot)
        self.assertFalse(dec.admitted)
        self.assertEqual(dec.quota_source, "quota_engine")

        # doctor --compute-cloud reads live headroom from UnifiedQuotaEngine (zero JSON read).
        doc_rep: dict[str, Any] = {"ready_cloud_slots": ["synth_groq_auth"]}
        attach_compute_cloud_doctor_report(doc_rep, {"models": [slot]})
        groq_rows = doc_rep["compute_cloud_bench"]["providers"]["groq"]
        self.assertEqual(groq_rows[0]["headroom_ratio"], 0.0)

    def test_closed_loop_learned_otpm_and_tpm_clamp_outbound_max_tokens(self) -> None:
        clock = [datetime(2026, 12, 30, 16, 0, 0, tzinfo=UTC)]
        eng = self._mem_engine(lambda: clock[0])
        reset_shared_quota_engine(eng)
        groq_slot = _synth_slot(
            "synth_groq_clamp", "groq", _GROQ_EP, "synth_groq_otpm_m", max_output_tokens=2048
        )
        local_slot = _synth_slot(
            "synth_local_unclamped", "local_gpu", _LOCAL_EP, "synth_loc_m", max_output_tokens=2048
        )
        sent_max_tokens: list[int] = []

        def transport(
            _url: str, _hdrs: Mapping[str, str], body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            payload = json.loads(body.decode("utf-8"))
            sent_max_tokens.append(int(payload["max_tokens"]))
            if len(sent_max_tokens) == 1:
                return HttpTransportResponse(
                    429,
                    "Request too large for model `synth_groq_otpm_m` on output tokens per minute "
                    "(OTPM): Limit 1000, Requested 1743",
                    {
                        "x-ratelimit-limit-requests": "100",
                        "x-ratelimit-remaining-requests": "95",
                        "x-ratelimit-reset-requests": "2h",
                        "x-ratelimit-limit-tokens": "8000",
                    },
                    20,
                )
            return HttpTransportResponse(
                200,
                _ok_chat_json(),
                {"x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "7950"},
                18,
            )

        adapter = GenericCatalogModelAdapter.for_openai_compatible_family(http_transport=transport)
        req = build_model_request_from_catalog(groq_slot, {"phase": "INIT"})
        with self.assertRaises(AdapterTransportError):
            adapter.invoke(req)
        self.assertEqual(sent_max_tokens, [2048])

        # Advance past 60s short cooldown; next call dynamically clamps max_tokens <= 1000.
        clock[0] += timedelta(seconds=65)
        adapter.invoke(req)
        self.assertEqual(len(sent_max_tokens), 2)
        self.assertLessEqual(sent_max_tokens[1], 1000)
        self.assertGreater(sent_max_tokens[1], 0)

        # Even after 200 returned looser header limit 8000, tighter learned_429 ceiling persists!
        clock[0] += timedelta(seconds=65)
        adapter.invoke(req)
        self.assertLessEqual(sent_max_tokens[2], 1000)

        # Total-TPM learned limit subtracts estimated input tokens dynamically.
        tpm_slot = _synth_slot(
            "synth_groq_tpm", "groq", _GROQ_EP, "synth_groq_tpm_m", max_output_tokens=2048
        )
        eng.record_call_result(
            tpm_slot,
            status_code=429,
            error_body="Request too large on tokens per minute (TPM): Limit 1000, Requested 1743",
            succeeded=False,
            now=clock[0],
        )
        clock[0] += timedelta(seconds=65)
        big_prompt_req = build_model_request_from_catalog(
            tpm_slot, {"phase": "INIT", "note": "x" * 800}
        )
        clamped_payload = adapter.build_request_payload(big_prompt_req)
        self.assertLess(clamped_payload["max_tokens"], 1000)
        self.assertGreater(clamped_payload["max_tokens"], 0)

        # Local loopback models stay completely unclamped.
        local_req = build_model_request_from_catalog(local_slot, {"phase": "INIT"})
        self.assertEqual(adapter.build_request_payload(local_req)["max_tokens"], 2048)

    def test_drain_refreshes_expired_reset_at_utc_and_preserves_metrics_on_keyboard_interrupt(
        self,
    ) -> None:
        now = datetime(2026, 12, 30, 16, 10, 0, tzinfo=UTC)
        expired_8m_ago = now - timedelta(minutes=8)
        clock = [now]
        eng = self._mem_engine(lambda: clock[0])
        groq_slot = _synth_slot("synth_groq_exp", "groq", _GROQ_EP, "synth_groq_stale_m")
        local_slot = _synth_slot("synth_loc_exp", "local_gpu", _LOCAL_EP, "synth_loc_stale_m")
        models = {"models": [groq_slot, local_slot]}

        # Seed an already-elapsed persisted reset_at_utc (8m ago) + blocked_until_utc.
        stale = blank_window_row(
            "groq",
            "model",
            "synth_groq_stale_m",
            "rpd",
            limit=1000,
            now_iso=to_iso_utc(expired_8m_ago) or "",
        )
        stale["used_value"] = 999
        stale["reset_at_utc"] = to_iso_utc(expired_8m_ago)
        stale["blocked_until_utc"] = to_iso_utc(expired_8m_ago)
        eng.store.upsert_window(stale)

        plan = build_drain_plan(
            eng,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=4),
            local_tz=UTC,
        )
        all_cloud = [*plan["expiring_first_wave"], *plan["standard_cloud_wave"]]
        self.assertEqual(len(all_cloud), 1)
        row = all_cloud[0]
        self.assertEqual(row["remaining_requests"], 1000)
        self.assertNotIn("0s (", row["reset_countdown_local"])
        self.assertGreater(datetime.fromisoformat(row["reset_at_utc"].replace("Z", "+00:00")), now)

        # Simulate Ctrl+C (KeyboardInterrupt) on the 2nd job after 1st calibration job succeeds.
        calls = {"n": 0, "projected": 0}

        def interrupt_runner(_item: Mapping[str, Any]) -> Mapping[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}
            raise KeyboardInterrupt

        def fake_projector() -> Mapping[str, Any]:
            calls["projected"] += 1
            return {"rows_ingested": 1}

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_drain_session(
                eng,
                models,
                mode="calibrate",
                for_duration="2h",
                reports_dir=Path(tmp),
                job_runner=interrupt_runner,
                warehouse_projector=fake_projector,
                max_parallel_lanes=1,
                now=now,
            )
            self.assertEqual(summary["status"], "interrupted")
            self.assertFalse(summary["catalogs_mutated"])
            metrics = summary["metrics"]
            self.assertTrue(metrics["interrupted"])
            self.assertTrue(metrics["interactive_reserve_restored"])
            self.assertEqual(metrics["jobs_completed"], 1)
            self.assertEqual(metrics["post_reset_skipped"], 0)
            self.assertEqual(metrics["warehouse_trials_projected"], 1)
            self.assertEqual(calls["projected"], 1)
            self.assertTrue(metrics["calls_by_provider"])
            self.assertTrue(metrics["calls_by_model"])
            brief = Path(summary["morning_brief_path"]).read_text(encoding="utf-8")
            self.assertIn("**Status**: `interrupted`", brief)
            self.assertIn("**Jobs Completed**: `1`", brief)
            self.assertIn("**Warehouse Trials Projected**: `1`", brief)
            # Interactive reserve restores in SQLite once status switches to interrupted.
            self.assertIsNone(eng.store.get_active_drain_session())

    def test_drain_discovery_funnel_filters_fast_fails_and_surfaces_graduation_brief(self) -> None:
        now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
        clock = [now]
        synth_pq = {
            "schema_maturity": "provisional",
            "scarcity_policy": {
                "scarce_rpd_ceiling": 100,
                "utilization_ramp_hours_before_reset": 4.0,
                "interactive_reserve_ratio": 0.2,
                "default_upstream_burst_cooldown_seconds": 120,
            },
            "offline_drain_policy": {
                "default_wake_buffer_minutes": 15,
                "default_max_cost_usd": 0.0,
                "allow_post_reset_budget_by_default": False,
                "default_modes": ["calibrate", "work", "mixed"],
                "max_consecutive_infra_errors_per_model": 3,
            },
            "providers": [
                {
                    "provider_id": "groq",
                    "tier": "free",
                    "limit_scope": "per_model",
                    "count_failed_requests_against_quota": False,
                    "reset_timezone": "UTC",
                    "account_windows": [],
                    "model_default_windows": [
                        {
                            "window_name": "rpd",
                            "metric": "requests",
                            "limit": 1000,
                            "reset_policy": "calendar_midnight_tz",
                            "timezone": "UTC",
                        }
                    ],
                    "status": "active",
                },
                {
                    "provider_id": "google_gemini",
                    "tier": "free",
                    "limit_scope": "per_model",
                    "count_failed_requests_against_quota": True,
                    "reset_timezone": "America/Los_Angeles",
                    "account_windows": [],
                    "model_default_windows": [
                        {
                            "window_name": "rpd",
                            "metric": "requests",
                            "limit": 20,
                            "reset_policy": "calendar_midnight_tz",
                            "timezone": "America/Los_Angeles",
                        }
                    ],
                    "model_overrides": [
                        {
                            "upstream_model": "synth_paid_only_chat",
                            "free_tier_supported": False,
                            "windows": [],
                        }
                    ],
                    "status": "active",
                },
            ],
        }
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(payload=synth_pq),
            store=store,
            clock=lambda: clock[0],
        )
        groq_base = _synth_slot("synth_groq_base", "groq", _GROQ_EP, "synth_groq_cataloged")
        gem_base = _synth_slot("synth_gem_base", "google_gemini", _GEM_EP, "synth_gem_cataloged")
        models = {"models": [groq_base, gem_base]}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "provider_models_cache.json"
            wl_path = root / "model_watchlist.json"
            ret_path = root / "models_retired.json"
            ret_path.write_text(
                json.dumps(
                    {
                        "retired_models": [
                            {"provider": "groq", "upstream_model": "synth_retired_chat"}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            save_model_watchlist(
                wl_path,
                {
                    "version": 1,
                    "entries": {
                        "groq|synth_watchlisted_chat": {
                            "provider": "groq",
                            "upstream_model": "synth_watchlisted_chat",
                            "consecutive_outage_probes": 2,
                        }
                    },
                    "recent_graduations": [],
                },
            )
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
                                "synth_groq_cataloged",  # cataloged -> skip
                                "synth_retired_chat",  # retired -> skip
                                "synth_watchlisted_chat",  # watchlisted -> skip
                                "synth_whisper_tts_v1",  # non-chat modality -> skip
                                "synth_good_untested_chat",  # eligible -> passes Stage 1 -> Layer 2
                                "synth_weak_untested_chat",  # eligible -> fast-fails Stage 1
                            ],
                        },
                        f"google_gemini|{_GEM_EP}": {
                            "provider": "google_gemini",
                            "endpoint_url": _GEM_EP,
                            "reachable": True,
                            "discovered_models": [
                                "synth_paid_only_chat",  # free_tier_supported=false -> skip
                                "synth_scarce_20rpd_chat",  # non-expiring scarce RPD -> skip
                            ],
                        },
                    },
                },
            )

            plan = build_drain_plan(
                eng,
                models,
                mode="calibrate",
                started_at_utc=now,
                ends_at_utc=now + timedelta(hours=4),
                provider_cache_path=cache_path,
                watchlist_path=wl_path,
                retired_models_path=ret_path,
            )
            discovered_items = [
                r
                for r in (*plan["expiring_first_wave"], *plan["standard_cloud_wave"])
                if r.get("is_discovered_candidate")
            ]
            discovered_names = {r["upstream_model"] for r in discovered_items}
            self.assertEqual(
                discovered_names, {"synth_good_untested_chat", "synth_weak_untested_chat"}
            )
            self.assertEqual(plan["discovered_candidates_planned"], 2)

            # Execute fast-fail funnel across waves.
            seen_stages: dict[str, list[tuple[str, str | None]]] = {}

            def funnel_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
                up = str(item["upstream_model"])
                if item.get("is_discovered_candidate"):
                    stage = str(item.get("funnel_stage") or "screen")
                    seen_stages.setdefault(up, []).append((stage, item.get("real_work_suite_id")))
                    if up == "synth_weak_untested_chat":
                        return {
                            "succeeded": True,
                            "screen_passed": False,
                            "status_code": 200,
                            "trials_recorded": 1,
                        }
                    return {
                        "succeeded": True,
                        "screen_passed": True,
                        "status_code": 200,
                        "trials_recorded": 1,
                    }
                return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

            summary = run_drain_session(
                eng,
                models,
                mode="calibrate",
                for_duration="2h",
                reports_dir=root / "reports",
                job_runner=funnel_runner,
                warehouse_projector=lambda: {"rows_ingested": 4},
                graduation_checker=lambda: [
                    {
                        "provider": "groq",
                        "upstream_model": "synth_good_untested_chat",
                        "sample_count": 4,
                        "pass_rate": 1.0,
                    }
                ],
                provider_cache_path=cache_path,
                watchlist_path=wl_path,
                retired_models_path=ret_path,
                max_iterations=12,
                now=now,
            )
            self.assertFalse(summary["catalogs_mutated"])
            # Weak model fast-failed after exactly 1 Stage 1 screen call (0 real_work calls!).
            self.assertEqual(seen_stages["synth_weak_untested_chat"], [("screen", None)])
            # Good model passed Stage 1 and advanced into Stage 2 Layer 2 real-work suites!
            good_stages = [s for s, _suite in seen_stages["synth_good_untested_chat"]]
            self.assertEqual(good_stages[0], "screen")
            self.assertIn("real_work", good_stages[1:])
            metrics = summary["metrics"]
            self.assertEqual(
                metrics["discovered_candidates_fast_failed"], ["groq:synth_weak_untested_chat"]
            )
            self.assertEqual(
                metrics["discovered_candidates_screen_passed"], ["groq:synth_good_untested_chat"]
            )
            self.assertEqual(len(metrics["graduation_eligible_models"]), 1)
            brief = Path(summary["morning_brief_path"]).read_text(encoding="utf-8")
            self.assertIn("Discovery Funnel Candidates", brief)
            self.assertIn("groq:synth_good_untested_chat", brief)
            self.assertIn("Newly Graduation-Eligible Models", brief)
            self.assertIn("Catalogs Mutated**: `False`", brief)

    def test_live_wiring_contract_gate_catches_single_quota_clamping_and_drain_regressions(
        self,
    ) -> None:
        self.assertEqual(validate_live_wiring_contracts(Path(".")), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in _WIRING_FILES:
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(rel), dst)
            self.assertEqual(validate_live_wiring_contracts(root), [])
            mutations = (
                (
                    "adapters/quota.py",
                    "state_path=None,",
                    "state_path=resolve_quota_state_path(),",
                    "shared_governor",
                ),
                (
                    "adapters/quota_parts/integration.py",
                    "note_aimd_pressure",
                    "record_pressure",
                    "note_aimd_pressure",
                ),
                (
                    "adapters/transport_parts/invoke_flow.py",
                    "clamp_outbound_max_tokens(",
                    "int(",
                    "clamp_outbound_max_tokens",
                ),
                (
                    "adapters/quota_engine/drain_planner.py",
                    "engine.refresh_window(quota, sc, spec, current)",
                    "engine.store.get_window(quota.provider_id, sc, "
                    "quota.upstream_model, spec.window_name) or {}",
                    "refresh_window",
                ),
                (
                    "adapters/quota_engine/drain_runner.py",
                    "except KeyboardInterrupt:",
                    "except ValueError:",
                    "KeyboardInterrupt",
                ),
            )
            for rel, old, new, needle in mutations:
                path = root / rel
                orig = path.read_text(encoding="utf-8")
                self.assertIn(old, orig)
                path.write_text(orig.replace(old, new), encoding="utf-8")
                hits = "\n".join(validate_live_wiring_contracts(root))
                self.assertIn(needle, hits, f"Expected {needle!r} hit after mutating {rel}")
                path.write_text(orig, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
