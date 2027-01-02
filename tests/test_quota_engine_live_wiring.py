"""End-to-end live-wiring synthetic regressions for UnifiedQuotaEngine, drain, and gate."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.cli import build_unified_cli_parser
from adapters.contracts import ModelInvocationRequest, SecretValue
from adapters.drain import build_drain_plan, handle_drain
from adapters.eval_parts.exploration_cooling import long_cooling_slot_ids
from adapters.model_check_parts.doctor_summary import format_doctor_summary
from adapters.model_check_parts.fault_attribution import attribute_http_fault
from adapters.model_check_parts.runner import run_model_check
from adapters.onboarding_parts.watchlist_probe import probe_due_watchlist_models
from adapters.quota import reset_shared_governor, resolve_quota_state_path, run_governed_http
from adapters.quota_engine import (
    DEFAULT_RUNTIME_STATE_DB_PATH,
    RuntimeStateStore,
    UnifiedQuotaEngine,
    load_provider_quotas_catalog,
    reset_shared_quota_engine,
    shared_quota_engine,
)
from adapters.quota_engine.probes import attach_quota_doctor_report
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.compute_cloud_scoring import rank_slots_with_compute_cloud
from adapters.transport import GenericCatalogModelAdapter
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.catalog_hygiene import (
    load_catalog_payload,
    validate_provider_quota_control_plane,
)

_GEM = "https://generativelanguage.googleapis.com/v1beta/openai"
_GROQ, _OR = "https://api.groq.com/openai/v1", "https://openrouter.ai/api/v1"
_CF = "https://api.cloudflare.com/client/v4/accounts/acct/ai/v1"
_AT = "openai_compatible_http"


class _Resolver:
    adapter_id = "local_env"

    def __init__(self, secret: str) -> None:
        self._s = secret

    def supports_environment(self, env: str) -> bool:
        return bool(env)

    def resolve(self, ref: str, *, environment: str = "local") -> SecretValue:
        return SecretValue(self._s, ref=ref) if environment else SecretValue(self._s, ref=ref)


def _req(sid: str, prov: str, ep: str, model: str) -> ModelInvocationRequest:
    return ModelInvocationRequest(
        sid,
        _AT,
        {"step": "synth"},
        "Reply OK.",
        provider=prov,
        endpoint_url=ep,
        upstream_model=model,
    )


def _slot(sid: str, prov: str, ep: str, model: str, sref: str | None = None) -> dict[str, Any]:
    row = {
        "model_id": sid,
        "adapter_type": _AT,
        "provider": prov,
        "endpoint_url": ep,
        "upstream_model": model,
        "status": "active",
    }
    return {**row, "secret_ref": sref} if sref else row


def _http(code: int, body: str, headers: Mapping[str, str] | None = None) -> HttpTransportResponse:
    return HttpTransportResponse(status_code=code, body=body, headers=dict(headers or {}))


class QuotaEngineLiveWiringTests(unittest.TestCase):
    @staticmethod
    def _clear_shared() -> None:
        reset_shared_governor(None)
        resolve_quota_state_path().unlink(missing_ok=True)

    def setUp(self) -> None:
        self._clear_shared()
        self.addCleanup(self._clear_shared)

    def _mem_engine(self, clock_fn: Any) -> UnifiedQuotaEngine:
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(),
            store=RuntimeStateStore(db_path=":memory:"),
            clock=clock_fn,
        )
        self.addCleanup(eng.store.close)
        return eng

    def test_run_governed_http_mirrors_200_groq_cloudflare_and_429_402(self) -> None:
        eng = shared_quota_engine()
        self.assertEqual(eng.store.db_path, ":memory:")
        self.assertNotEqual(str(eng.store.db_path), str(DEFAULT_RUNTIME_STATE_DB_PATH))
        seen, ts = {"leases": 0}, "2000-01-01T00:00:00Z"
        lkw = {"provider": "groq", "scope_type": "model", "scope_key": "synth_g_fast"}
        hdrs = {
            "x-ratelimit-limit-requests": "1000",
            "x-ratelimit-remaining-requests": "980",
            "x-ratelimit-reset-requests": "2h",
            "x-ratelimit-limit-tokens": "8000",
            "x-ratelimit-remaining-tokens": "7400",
        }

        def groq_ok() -> HttpTransportResponse:
            seen["leases"] = eng.store.count_active_leases(now_iso_utc=ts, **lkw)
            return _http(200, json.dumps({"usage": {"total_tokens": 120}}), hdrs)

        run_governed_http(_req("synth_g1", "groq", _GROQ, "synth_g_fast"), groq_ok)
        self.assertEqual(
            (seen["leases"], eng.store.count_active_leases(now_iso_utc=ts, **lkw)), (1, 0)
        )
        rpd = eng.store.get_window("groq", "model", "synth_g_fast", "rpd")
        assert rpd is not None
        self.assertEqual((rpd["used_value"], rpd["source"]), (20, "live_header"))
        cf_b = json.dumps({"usage": {"prompt_tokens": 150, "completion_tokens": 100}})
        run_governed_http(
            _req("synth_cf1", "cloudflare_workers_ai", _CF, "synth_cf_m"), lambda: _http(200, cf_b)
        )
        cf = eng.store.get_window(
            "cloudflare_workers_ai", "account", "cloudflare_workers_ai", "daily_neurons"
        )
        assert cf is not None
        self.assertEqual(cf["used_value"], 25)
        for sid, prov, ep, up, code, body in (
            ("synth_g429", "google_gemini", _GEM, "synth_gem_429", 429, "Daily quota exceeded"),
            ("synth_or402", "openrouter", _OR, "synth_or_paid", 402, "Insufficient credits"),
        ):
            run_governed_http(_req(sid, prov, ep, up), lambda c=code, b=body: _http(c, b))  # type: ignore[misc]
        self.assertFalse(eng.check_admission("google_gemini", "synth_gem_429").admitted)
        self.assertTrue(eng.check_admission("openrouter", "synth_or_paid").tier_unavailable)

    def test_default_admission_scoring_and_cooling_enforce_shared_engine(self) -> None:
        eng = shared_quota_engine()
        blk = _slot("synth_gem_blk", "google_gemini", _GEM, "synth_gem_blk_up")
        ok_s = _slot("synth_groq_ok", "groq", _GROQ, "synth_groq_ok_up")
        eng.record_call_result(blk, status_code=402, error_body="payment required", succeeded=False)
        ctrl = TelemetryAdmissionController()
        self.assertEqual((ctrl.admit(blk).admitted, ctrl.admit(ok_s).admitted), (False, True))
        ranked, headroom = rank_slots_with_compute_cloud(
            ["synth_gem_blk", "synth_groq_ok"], {"synth_gem_blk": blk, "synth_groq_ok": ok_s}
        )
        self.assertEqual((ranked[0], headroom["synth_gem_blk"]), ("synth_groq_ok", 0.0))
        self.assertEqual(long_cooling_slot_ids({}, [blk, ok_s], time.time()), {"synth_gem_blk"})

    def test_doctor_quota_openrouter_probe_and_summary_dedup(self) -> None:
        now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(lambda: now)
        tok = "sk-or-v1-liveprobe-redacted-987654321"
        sref = "secret://local_env/workspace/openrouter_api_key"
        models = {"models": [_slot("synth_or_s", "openrouter", _OR, "synth_or_m", sref)]}
        for _ in range(4):
            eng.record_call_result("openrouter", "synth_or_m", status_code=200, now=now)
        urls: list[str] = []
        probe_data = {
            "is_free_tier": True,
            "limit": None,
            "limit_remaining": None,
            "usage_daily": 0.0,
            "rate_limit": {"requests": 20, "interval": "60s"},
            "echo": tok,
        }

        def _get(u: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            urls.append(u)
            return _http(200, json.dumps({"data": probe_data}))

        report: dict[str, Any] = {"status": "ready", "ready_cloud_slots": ["synth_or_s"]}
        attach_quota_doctor_report(
            report,
            models,
            engine=eng,
            now=now,
            secret_resolver=_Resolver(tok),
            http_transport=_get,
            run_live_probes=True,
        )
        self.assertEqual(
            (urls, tok in json.dumps(report)), (["https://openrouter.ai/api/v1/key"], False)
        )
        rpd = eng.store.get_window("openrouter", "account", "openrouter", "free_rpd")
        rpm = eng.store.get_window("openrouter", "account", "openrouter", "free_rpm")
        assert rpd is not None and rpm is not None
        self.assertEqual((rpd["used_value"], rpd["source"]), (4, "live_probe"))
        self.assertEqual((rpm["used_value"], rpm["limit_value"]), (4, 20))
        report["compute_cloud_bench"] = {"providers": {}, "catalogs_mutated": False}
        s = format_doctor_summary(report, show_compute_cloud=True, show_quota=True)
        self.assertEqual(s.count("Catalogs mutated: False"), 1)

    def test_synthetic_probes_spend_zero_chat_calls_on_scarce_rpd(self) -> None:
        calls = {"n": 0}

        def fail_call(*_a: Any) -> HttpTransportResponse:
            calls["n"] += 1
            return _http(200, "{}")

        slot = _slot("synth_scarce", "google_gemini", _GEM, "synth_scarce_20rpd")
        mcat, resv = {"models": [slot]}, _Resolver("synth-key")
        kw: dict[str, Any] = {
            "models_catalog": mcat,
            "secret_resolver": resv,
            "http_transport": fail_call,
        }
        rep = run_model_check(
            "synth_scarce", "Reply OK.", secrets_catalog={"adapters": []}, is_probe=True, **kw
        )
        self.assertEqual(rep["error"]["failure_id"], "scarce_rpd_probe_blocked")
        attr = attribute_http_fault(
            status_code=400,
            raw_error_detail="bad request",
            slot=slot,
            request=_req("synth_scarce", "google_gemini", _GEM, "synth_scarce_20rpd"),
            adapter=GenericCatalogModelAdapter.for_catalog_models(mcat, http_transport=fail_call),
            **kw,
        )
        self.assertEqual((attr["probes_run"], attr["fault_class"]), (0, "scarce_rpd_probe_blocked"))
        wl_e = {
            "provider": "google_gemini",
            "upstream_model": "synth_scarce_20rpd",
            "slot_id": "synth_scarce",
            "next_probe_at_utc": "2020-01-01T00:00:00Z",
        }
        wl = probe_due_watchlist_models(
            {"entries": {"g|s": wl_e}}, mcat, secret_resolver=resv, http_transport=fail_call
        )
        self.assertEqual(
            (wl["probed_count"], wl["skipped"][0]["reason"], calls["n"]),
            (0, "scarce_rpd_probe_blocked", 0),
        )

    def test_handle_drain_concurrent_multi_wave_and_morning_brief(self) -> None:
        clock = [datetime(2026, 1, 16, 4, 0, 0, tzinfo=UTC)]
        eng = self._mem_engine(lambda: clock[0])
        reset_shared_quota_engine(eng)
        models = {
            "models": [
                _slot("synth_loc", "local_gpu", "http://localhost:11434/v1", "synth_loc_m"),
                _slot("synth_gem_a", "google_gemini", _GEM, "synth_gem_alpha"),
                _slot("synth_gem_b", "google_gemini", _GEM, "synth_gem_beta"),
                _slot("synth_zai", "zai", "https://api.z.ai/api/paas/v4", "synth_zai_fast"),
                _slot("synth_nim", "nvidia_nim", "https://integrate.api.nvidia.com/v1", "synth_n"),
            ]
        }
        plan = build_drain_plan(
            eng,
            models,
            mode="mixed",
            started_at_utc=clock[0],
            ends_at_utc=clock[0] + timedelta(hours=8),
        )
        std = {r["slot_id"]: r["limit_requests"] for r in plan["standard_cloud_wave"]}
        self.assertEqual((std["synth_zai"], std["synth_nim"]), (20, 40))
        tids, lock = set(), threading.Lock()

        def fake_eval(_item: Mapping[str, Any], **_kw: Any) -> Mapping[str, Any]:
            with lock:
                tids.add(threading.get_ident())
            time.sleep(0.01)
            with lock:
                clock[0] = datetime(2026, 1, 16, 12, 0, 0, tzinfo=UTC)
            return {"succeeded": True, "status_code": 200, "total_tokens": 50, "trials_recorded": 1}

        args = build_unified_cli_parser().parse_args(
            ["drain", "--for", "8h", "--mode", "mixed", "--no-prompt", "--json"]
        )
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            drain_kw: dict[str, Any] = {
                "engine": eng,
                "models_catalog": models,
                "eval_hook": fake_eval,
                "work_hook": lambda _i, **_k: {"succeeded": True, "status_code": 200},
                "warehouse_projector": lambda: {"rows_ingested": 3},
                "reports_dir": Path(tmp),
            }
            with redirect_stdout(buf):
                self.assertEqual(handle_drain(args, **drain_kw), 0)
            payload = json.loads(buf.getvalue())
            m = payload["metrics"]
            self.assertEqual(
                (m["waves_executed"] >= 1, m["concurrent_batches_executed"] >= 1), (True, True)
            )
            self.assertEqual(
                (m["warehouse_trials_projected"], m["interactive_reserve_restored"]), (3, True)
            )
            brief = Path(payload["morning_brief_path"]).read_text(encoding="utf-8")
            self.assertTrue(
                "Calls Consumed" in brief and "Warehouse Trials Projected**: `3`" in brief
            )
            self.assertGreaterEqual(len(tids), 2)

    def test_provider_quota_control_plane_gate_live_and_violations(self) -> None:
        self.assertEqual(validate_provider_quota_control_plane(Path(".")), [])
        pq_doc, err = load_catalog_payload(Path("catalogs/provider_quotas.json"))
        self.assertIsNone(err)
        assert pq_doc is not None
        bad_m = {
            "models": [
                {**_slot("synth_p", "google_gemini", _GEM, "synth_m"), "quota_pool_key": "bad"},
                _slot("synth_u", "synth_unknown_vendor", _GEM, "synth_u_m"),
            ]
        }
        hits = validate_provider_quota_control_plane(
            models_payload=bad_m, provider_quotas_payload=pq_doc
        )
        self.assertTrue(
            any("quota_pool_key" in f for f in hits)
            and any("synth_unknown_vendor" in f for f in hits)
        )
        bad_w = {
            "window_name": "w",
            "metric": "requests",
            "limit": 10,
            "reset_policy": "calendar_midnight_tz",
            "timezone": "Mars/Olympus",
        }
        bad_pq = {
            "providers": [
                {"provider_id": "synth_pm", "limit_scope": "per_model", "account_windows": [bad_w]},
                {"provider_id": "synth_aw", "limit_scope": "account_wide", "account_windows": []},
            ]
        }
        pq_hits = validate_provider_quota_control_plane(
            models_payload={"models": []}, provider_quotas_payload=bad_pq
        )
        for marker in ("account_windows == []", "non-empty account_windows", "Mars/Olympus"):
            self.assertTrue(any(marker in f for f in pq_hits))
