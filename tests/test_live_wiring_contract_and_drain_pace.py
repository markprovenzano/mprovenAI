"""Synthetic regressions for live-wiring gate, cross-catalog refs, drain pace, and watchlist."""

from __future__ import annotations

import gc
import json
import shutil
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.contracts import EnvSecretResolver, SecretResolverRegistry
from adapters.onboarding_parts.discovery import run_runtime_doctor
from adapters.onboarding_parts.model_watchlist import (
    LIFECYCLE_CANDIDATE,
    load_model_watchlist,
    record_watchlist_outage,
    save_model_watchlist,
)
from adapters.onboarding_parts.watchlist_probe import probe_due_watchlist_models
from adapters.onboarding_parts.watchlist_sync import is_outage_run, run_due_watchlist_probes
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.drain.planner import _is_scarce_quota, build_drain_plan
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.secret_parts.bitwarden import (
    BitwardenCommandResult,
    BitwardenSecretResolver,
    clear_cache,
)
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.catalog_hygiene import (
    validate_cross_catalog_model_references,
    validate_live_wiring_contracts,
)
from mprovenAI.harness.code_checks import canonical_model_slot_naming_check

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

_SYNTH_QUOTA_RAW = """
{"schema_maturity":"provisional",
 "scarcity_policy":{"scarce_rpd_ceiling":100,"utilization_ramp_hours_before_reset":4.0,
  "interactive_reserve_ratio":0.2,"default_upstream_burst_cooldown_seconds":120},
 "offline_drain_policy":{"default_wake_buffer_minutes":15,"default_max_cost_usd":0.0,
  "allow_post_reset_budget_by_default":false,"default_modes":["calibrate","work","mixed"],
  "max_consecutive_infra_errors_per_model":3},
 "providers":[
  {"provider_id":"synth_m","tier":"trial","limit_scope":"hybrid","reset_timezone":"UTC",
   "count_failed_requests_against_quota":false,"status":"active","model_default_windows":[],
   "account_windows":[{"window_name":"mon","metric":"requests","limit":1000,
    "reset_policy":"calendar_month_utc"}]},
  {"provider_id":"synth_z","tier":"free","limit_scope":"per_model","reset_timezone":"UTC",
   "count_failed_requests_against_quota":false,"status":"active","account_windows":[],
   "model_default_windows":[{"window_name":"rpd","metric":"requests","limit":0,
    "reset_policy":"calendar_midnight_tz","timezone":"UTC"}]},
  {"provider_id":"synth_h","tier":"free","limit_scope":"per_model","reset_timezone":"UTC",
   "count_failed_requests_against_quota":false,"status":"active","account_windows":[],
   "model_default_windows":[{"window_name":"rpd","metric":"requests","limit":1000,
    "reset_policy":"calendar_midnight_tz","timezone":"UTC"}]}]}
"""


def _bw_res(payload: Mapping[str, Any]) -> BitwardenCommandResult:
    return BitwardenCommandResult(0, json.dumps(payload), "")


def _slot(mid: str, prov: str, up: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = json.loads(
        '{"slot_kind":"concrete","adapter_type":"openai_compatible","api_path":"/chat/completions",'
        '"auth_header":"Authorization","auth_scheme":"Bearer","privacy_tier":"cloud_zero_retention",'
        '"cost_per_1m_input":0.0,"cost_per_1m_output":0.0,"status":"active"}'
    )
    ep = f"https://{prov}.synth.invalid/v1"
    return {
        **base,
        "model_id": mid,
        "provider": prov,
        "endpoint_url": ep,
        "upstream_model": up,
        **extra,
    }


def _wl_doc(*models: str, prov: str = "synth_c", slot: str = "synth_bw") -> dict[str, Any]:
    tmpl: dict[str, Any] = {
        "provider": prov,
        "slot_id": slot,
        "consecutive_outage_probes": 1,
        "next_probe_epoch": 5.0,
    }
    return {
        "version": 1,
        "entries": {f"{prov}|{m}": {**tmpl, "upstream_model": m} for m in models},
        "recent_graduations": [],
    }


class LiveWiringGateAndDrainPaceTests(unittest.TestCase):
    def test_live_wiring_contract_gate_passes_live_and_catches_ast_mutations(self) -> None:
        self.assertEqual(validate_live_wiring_contracts(Path(".")), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in _WIRING_FILES:
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(rel), dst)
            self.assertEqual(validate_live_wiring_contracts(root), [])
            muts = (
                ("adapters/quota.py", ", quota_engine=shared_quota_engine()", "run_governed_http"),
                (
                    "adapters/quota_engine/compat_bridge.py",
                    "build_default_drain_job_runner",
                    "handle_drain",
                ),
                (
                    "adapters/onboarding_parts/watchlist_probe.py",
                    "secret_ref_override=secret_ref_override,",
                    "_execute_bounded_probe",
                ),
            )
            for rel, old, needle in muts:
                p = root / rel
                orig = p.read_text(encoding="utf-8")
                p.write_text(
                    orig.replace(old, "_noop" if old.isidentifier() else ""), encoding="utf-8"
                )
                self.assertIn(needle, "\n".join(validate_live_wiring_contracts(root)))
                p.write_text(orig, encoding="utf-8")
            dp = root / "adapters/quota_engine/drain/planner.py"
            dp.write_text(
                dp.read_text(encoding="utf-8") + "\ndef _run_single_pass(): pass\n",
                encoding="utf-8",
            )
            self.assertIn(
                "single-pass drain bypass", "\n".join(validate_live_wiring_contracts(root))
            )

    def test_cross_catalog_reference_integrity_catches_dangling_legacy_ids(self) -> None:
        self.assertEqual(validate_cross_catalog_model_references(Path(".")), [])
        self.assertEqual(canonical_model_slot_naming_check(Path(".")), [])
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "catalogs"
            cdir.mkdir(parents=True, exist_ok=True)
            m_a = _slot("cloud_groq_synth_a", "groq", "synth-a", legacy_slot_ids=["synth_old_a"])
            m_b = _slot("cloud_groq_synth_b", "groq", "synth-b", fallback_chain=["synth_old_a"])
            docs = {
                "models.json": {"models": [m_a, m_b]},
                "routers.json": {
                    "routers": [
                        {"router_id": "synth_r1", "default_fallback_target": "synth_old_a"},
                        {"router_id": "synth_r2", "default_fallback_target": "init_handler"},
                    ]
                },
                "roadmap.json": {
                    "slices": [{"slice_id": "s1", "target_model_slots": ["synth_old_a", "synth_x"]}]
                },
            }
            for fn, doc in docs.items():
                (cdir / fn).write_text(json.dumps(doc), encoding="utf-8")
            joined = "\n".join(canonical_model_slot_naming_check(Path(tmp)))
            for msg in (
                "fallback_chain): dangling legacy_slot_id 'synth_old_a'",
                "default_fallback_target): dangling legacy_slot_id 'synth_old_a'",
                "target_model_slots): dangling legacy_slot_id 'synth_old_a'",
                "unknown model_id reference 'synth_x'",
            ):
                self.assertIn(msg, joined)

    def test_monthly_trial_pace_guard_and_zero_limit_scarcity(self) -> None:
        cat = load_provider_quotas_catalog(payload=json.loads(_SYNTH_QUOTA_RAW))
        models = {
            "models": [
                _slot("synth_ms", "synth_m", "synth-m-chat"),
                _slot("synth_zs", "synth_z", "synth-z-chat"),
                _slot("synth_hs", "synth_h", "synth-h-chat"),
            ]
        }
        day2 = datetime(2026, 1, 2, 4, 0, 0, tzinfo=UTC)
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        eng = UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: day2)
        p2 = build_drain_plan(
            eng,
            models,
            mode="calibrate",
            started_at_utc=day2,
            ends_at_utc=day2 + timedelta(hours=8),
        )
        w1 = {r["slot_id"] for r in p2["expiring_first_wave"]}
        w2_by_id = {r["slot_id"]: r for r in p2["standard_cloud_wave"]}
        # Day 2 monthly pool paces proportionally (48/1000) rather than uncapped monthly burn;
        # zero-limit synth_zs stays excluded from Wave 2 and high-RPD synth_hs enters Wave 2.
        self.assertNotIn("synth_ms", w1)
        self.assertEqual(w2_by_id["synth_ms"]["pacing_layer"], "reset_proportional")
        self.assertEqual(w2_by_id["synth_ms"]["session_budget_cap"], 48)
        self.assertNotIn("synth_zs", w2_by_id)
        self.assertIn("synth_hs", w2_by_id)
        self.assertTrue(_is_scarce_quota(cat.resolve("synth_z", "synth-z-chat"), 100, current=day2))
        end_dt = datetime(2026, 1, 31, 20, 0, 0, tzinfo=UTC)
        p_end = build_drain_plan(
            eng,
            models,
            mode="calibrate",
            started_at_utc=end_dt,
            ends_at_utc=end_dt + timedelta(hours=8),
        )
        self.assertIn("synth_ms", {r["slot_id"] for r in p_end["expiring_first_wave"]})

    def test_bitwarden_weakref_cache_prevents_reused_runner_id_collisions(self) -> None:
        clear_cache()
        sess = {"BW_SESSION": "synth-s"}.get

        def _mk(val: str) -> Any:
            return lambda _a: _bw_res({"login": {"password": val}})

        for idx in range(30):
            tok = f"synth-bw-{idx}"
            res = BitwardenSecretResolver(command_runner=_mk(tok), session_getter=sess)
            self.assertEqual(res.resolve("secret://bitwarden/workspace/synth_k").reveal(), tok)
            del res
            gc.collect()

        class _Bound:
            calls = 0

            def run(self, _a: Sequence[str]) -> BitwardenCommandResult:
                self.calls += 1
                return _bw_res({"login": {"password": "synth-bm"}})

        bound = _Bound()
        rb = BitwardenSecretResolver(command_runner=bound.run, session_getter=sess)
        ref = "secret://bitwarden/workspace/synth_bm"
        self.assertEqual(
            (rb.resolve(ref).reveal(), rb.resolve(ref).reveal(), bound.calls),
            ("synth-bm", "synth-bm", 1),
        )
        clear_cache()
        self.assertEqual((rb.resolve(ref).reveal(), bound.calls), ("synth-bm", 2))

    def test_watchlist_secret_backend_handoff_fault_isolation_and_non_chat_pruning(self) -> None:
        mcat = {
            "models": [
                _slot("synth_bw", "synth_c", "synth/chat-v1", secret_ref="secret://local_env/s/k")
            ]
        }
        scat = {
            "adapters": [
                {"id": "bitwarden", "status": "active", "preference_rank": 1},
                {"id": "local_env", "status": "active", "preference_rank": 3},
            ]
        }

        def _bw(args: Sequence[str]) -> BitwardenCommandResult:
            return _bw_res(
                {"status": "unlocked"}
                if args[:1] == ["status"]
                else {"login": {"password": "synth-ok"}}
            )

        reg = SecretResolverRegistry(
            [
                BitwardenSecretResolver(command_runner=_bw, session_getter={"BW_SESSION": "s"}.get),
                EnvSecretResolver(env_getter=lambda _k: None),
            ]
        )
        seen: list[str] = []

        def ok_http(_u: str, hdrs: Any, _b: bytes, _t: int) -> HttpTransportResponse:
            seen.append(str(hdrs.get("Authorization") or ""))
            return HttpTransportResponse(status_code=200, body='{"choices":[]}', headers={})

        with tempfile.TemporaryDirectory() as tmp:
            wlp = Path(tmp) / "wl.json"
            save_model_watchlist(wlp, _wl_doc("synth/chat-v1", "synth/synth-translate-4b"))
            doc_kw: dict[str, Any] = {
                "secrets_catalog": scat,
                "secret_resolver": reg,
                "preferred_secret_backend": "bitwarden",
                "watchlist_path": wlp,
                "discover_cloud_models": False,
                "probe_watchlist": True,
                "http_transport": ok_http,
                "clock": lambda: 500.0,
            }
            wp = run_runtime_doctor(mcat, **doc_kw)["watchlist_probes"]
            self.assertEqual((seen, wp["probed_count"]), (["Bearer synth-ok"], 1))
            self.assertEqual(wp["graduated"][0]["lifecycle_state"], LIFECYCLE_CANDIDATE)
            self.assertTrue(
                any(s["reason"] == "skipped_by_modality" for s in wp["skipped"])
                and not load_model_watchlist(wlp)["entries"]
            )
            save_model_watchlist(wlp, _wl_doc("synth/chat-v2"))
            calls = {"n": 0}

            def fail_http(_u: str, _h: Any, _b: bytes, _t: int) -> HttpTransportResponse:
                calls["n"] += 1
                return HttpTransportResponse(status_code=500, body="", headers={})

            empty = SecretResolverRegistry([EnvSecretResolver(env_getter=lambda _k: None)])
            miss = run_due_watchlist_probes(
                mcat,
                watchlist_path=wlp,
                secret_resolver=empty,
                secrets_catalog={"adapters": [{"id": "local_env", "status": "active"}]},
                http_transport=fail_http,
                now=500.0,
            )
            assert miss is not None
            strikes = load_model_watchlist(wlp)["entries"]["synth_c|synth/chat-v2"][
                "consecutive_outage_probes"
            ]
            self.assertEqual(
                (miss["probed_count"], calls["n"], miss["skipped"][0]["reason"], strikes),
                (0, 0, "secret_unavailable", 1),
            )
        unset = "ephemeral environment variable 'MPROVENAI_SECRET_X' is unset for secret://local_env/a/b"
        for run in (
            {"failure_reason": "missing_secret", "dead_model": True},
            {"failure_reason": "model_unavailable", "last_error_reason": unset},
            {"upstream_model": "synth/synth-translate-4b", "last_http_status": 503},
        ):
            self.assertFalse(is_outage_run(run))
        self.assertIsNone(
            record_watchlist_outage(
                {"entries": {}}, provider="synth_c", upstream_model="synth/synth-embed-v1"
            )
        )
        seen.clear()
        r3 = probe_due_watchlist_models(
            _wl_doc("synth/chat-v3"),
            mcat,
            secret_resolver=reg,
            secrets_catalog=scat,
            http_transport=ok_http,
            resolved_backends={"synth_bw": "bitwarden"},
            now=500.0,
        )
        self.assertEqual((r3["probed_count"], seen), (1, ["Bearer synth-ok"]))
