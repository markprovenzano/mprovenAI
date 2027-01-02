"""Synthetic regressions for UnifiedQuotaEngine, provider_quotas catalog, and compat bridges."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.cli import build_unified_cli_parser, doctor_argv
from adapters.contracts import SecretValue
from adapters.eval_parts.scheduling.explore_state import long_cooling_slot_ids
from adapters.onboarding_parts.model_onboard_synth import (
    ModelOnboardRequest,
    synthesize_model_entry,
)
from adapters.quota_engine.catalog import (
    DEFAULT_PROVIDER_QUOTAS_CATALOG_PATH,
    load_provider_quotas_catalog,
    parse_quota_cell,
    parse_quota_cell_limit,
)
from adapters.quota_engine.clock_resets import next_window_reset_utc, parse_iso_utc
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.probes import probe_provider_live_quota
from adapters.quota_engine.report import attach_quota_doctor_report, format_quota_table
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.compute_cloud_scoring import rank_slots_with_compute_cloud
from adapters.transport_parts.constants import HttpTransportResponse

from mprovenAI.harness.catalog_hygiene import load_catalog_payload


def _slot(sid: str, provider: str, model: str) -> dict[str, str]:
    return {"model_id": sid, "provider": provider, "upstream_model": model}


def _ovr(
    name: str, rpm: int, tpm: int, rpd: int, aliases: list[str] | None = None
) -> dict[str, Any]:
    la = "America/Los_Angeles"
    entry: dict[str, Any] = {
        "upstream_model": name,
        "free_tier_supported": True,
        "windows": [
            {
                "window_name": "rpm",
                "metric": "requests",
                "limit": rpm,
                "reset_policy": "rolling_seconds",
                "window_seconds": 60,
            },
            {
                "window_name": "tpm",
                "metric": "tokens",
                "limit": tpm,
                "reset_policy": "rolling_seconds",
                "window_seconds": 60,
            },
            {
                "window_name": "rpd",
                "metric": "requests",
                "limit": rpd,
                "reset_policy": "calendar_midnight_tz",
                "timezone": la,
            },
        ],
    }
    if aliases:
        entry["aliases"] = aliases
    return entry


def _synth_payload() -> dict[str, Any]:
    loaded, err = load_catalog_payload(DEFAULT_PROVIDER_QUOTAS_CATALOG_PATH)
    assert err is None and loaded is not None
    doc = copy.deepcopy(loaded)
    for prov in doc["providers"]:
        if prov["provider_id"] == "google_gemini":
            prov["model_overrides"] = [
                _ovr("synth_alpha_20rpd", 50, 250000, 20),
                _ovr("synth_beta_500rpd", 15, 250000, 500, ["synth_beta_alias"]),
                _ovr("synth_tight_tpm", 30, 16000, 14400),
                {"upstream_model": "synth_paid_only", "free_tier_supported": False, "windows": []},
            ]
    return doc


class _FakeSecretResolver:
    adapter_id = "local_env"

    def __init__(self, value: str) -> None:
        self._value = value

    def supports_environment(self, environment: str) -> bool:
        del environment
        return True

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        del environment
        return SecretValue(self._value, ref=secret_ref)


class UnifiedQuotaEngineAndCatalogTests(unittest.TestCase):
    def _make_engine(self, now: datetime) -> UnifiedQuotaEngine:
        cat = load_provider_quotas_catalog(payload=_synth_payload())
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        return UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: now)

    def test_live_provider_quotas_catalog_and_gemini_pool_removal(self) -> None:
        live = load_provider_quotas_catalog()
        pids = {p.provider_id for p in live.list_providers()}
        expected = {
            "google_gemini",
            "groq",
            "nvidia_nim",
            "openrouter",
            "cohere",
            "cloudflare_workers_ai",
            "zai",
            "local_gpu",
        }
        self.assertTrue(expected.issubset(pids))
        gem = live.get_provider("google_gemini")
        assert gem is not None
        self.assertEqual(gem.limit_scope, "per_model")
        self.assertEqual(gem.account_windows, ())
        self.assertTrue(gem.count_failed_requests_against_quota)
        models_doc, err = load_catalog_payload(Path("catalogs/models.json"))
        self.assertIsNone(err)
        assert models_doc is not None
        for entry in models_doc.get("models", []):
            if entry.get("provider") == "google_gemini":
                self.assertNotEqual(entry.get("quota_pool_key"), "google_gemini:shared_project")
        sib = {
            "model_id": "synth_existing_gem",
            "provider": "google_gemini",
            "endpoint_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "quota_pool_key": "google_gemini:shared_project",
            "status": "active",
        }
        req = ModelOnboardRequest(provider="google_gemini", upstream_model="synth_new_model")
        synth_entry, _ = synthesize_model_entry(req, [sib])
        self.assertNotIn("quota_pool_key", synth_entry)

    def test_per_model_isolation_pacific_pst_and_pdt_and_auto_clear(self) -> None:
        pst_now = datetime(2026, 1, 15, 20, 0, 0, tzinfo=UTC)
        pst_reset = next_window_reset_utc(
            "calendar_midnight_tz", now=pst_now, tz_name="America/Los_Angeles"
        )
        assert pst_reset is not None
        self.assertEqual(pst_reset, datetime(2026, 1, 16, 8, 0, 0, tzinfo=UTC))
        pdt_now = datetime(2026, 7, 15, 20, 0, 0, tzinfo=UTC)
        pdt_reset = next_window_reset_utc(
            "calendar_midnight_tz", now=pdt_now, tz_name="America/Los_Angeles"
        )
        self.assertEqual(pdt_reset, datetime(2026, 7, 16, 7, 0, 0, tzinfo=UTC))

        engine = self._make_engine(pst_now)
        slot_a = _slot("synth_a", "google_gemini", "synth_alpha_20rpd")
        slot_b = _slot("synth_b", "google_gemini", "synth_beta_500rpd")
        for _ in range(20):
            engine.record_call_result(slot_a, status_code=200, succeeded=True, now=pst_now)
        dec_a = engine.check_admission(slot_a, stakes="high_stakes", now=pst_now)
        self.assertFalse(dec_a.admitted)
        self.assertEqual(dec_a.reason, "window_exhausted")
        self.assertEqual(parse_iso_utc(dec_a.blocked_until_utc), pst_reset)
        self.assertTrue(engine.check_admission(slot_b, stakes="standard", now=pst_now).admitted)

        pool_key = "pool|google_gemini|generativelanguage.googleapis.com|abc"
        pool_state = {"pools": {pool_key: {"cooldown_until": pst_now.timestamp() + 999}}}
        cooled = long_cooling_slot_ids(
            pool_state, [slot_a, slot_b], pst_now.timestamp(), quota_engine=engine
        )
        self.assertEqual(cooled, {"synth_a"})
        after = pst_reset + timedelta(seconds=1)
        self.assertTrue(engine.check_admission(slot_a, stakes="standard", now=after).admitted)

    def test_groq_header_mapping_updates_rpd_and_tpm_independently(self) -> None:
        now = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
        engine = self._make_engine(now)
        slot = _slot("synth_groq", "groq", "synth_fast")
        hdrs = {
            "x-ratelimit-limit-requests": "1000",
            "x-ratelimit-remaining-requests": "950",
            "x-ratelimit-reset-requests": "2h30m",
            "x-ratelimit-limit-tokens": "8000",
            "x-ratelimit-remaining-tokens": "1200",
            "x-ratelimit-reset-tokens": "45s",
        }
        engine.record_call_result(slot, status_code=200, headers=hdrs, succeeded=True, now=now)
        rpd = engine.store.get_window("groq", "model", "synth_fast", "rpd")
        tpm = engine.store.get_window("groq", "model", "synth_fast", "tpm")
        assert rpd is not None and tpm is not None
        self.assertEqual(
            (rpd["limit_value"], rpd["used_value"], rpd["source"]), (1000, 50, "live_header")
        )
        self.assertEqual(
            (tpm["limit_value"], tpm["used_value"], tpm["source"]), (8000, 6800, "live_header")
        )

    def test_nvidia_nim_account_wide_shared_window_and_headerless_429_burst(self) -> None:
        now = datetime(2026, 4, 1, 12, 0, 0, tzinfo=UTC)
        engine = self._make_engine(now)
        nim_a = _slot("synth_nim_a", "nvidia_nim", "synth_m1")
        nim_b = _slot("synth_nim_b", "nvidia_nim", "synth_m2")
        for _ in range(40):
            engine.record_call_result(nim_a, status_code=200, succeeded=True, now=now)
        self.assertFalse(engine.check_admission(nim_b, now=now).admitted)
        cooled = long_cooling_slot_ids({}, [nim_a, nim_b], now.timestamp(), quota_engine=engine)
        self.assertEqual(cooled, {"synth_nim_a", "synth_nim_b"})
        later = now + timedelta(seconds=65)
        res = engine.record_call_result(
            nim_a,
            status_code=429,
            headers={},
            error_body="Too Many Requests",
            succeeded=False,
            now=later,
        )
        cls = res["classification"]
        self.assertEqual(cls["category"], "upstream_transient_burst")
        self.assertGreaterEqual(cls["retry_after_seconds"], 60)
        self.assertLessEqual(cls["retry_after_seconds"], 300)

    def test_openrouter_live_probe_persists_state_with_secret_redaction(self) -> None:
        now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)
        engine = self._make_engine(now)
        secret_tok = "sk-or-v1-supersecretvalue9999999999"
        seen_headers: dict[str, str] = {}

        def fake_get(url: str, headers: Mapping[str, str], timeout_s: int) -> HttpTransportResponse:
            del url, timeout_s
            seen_headers.update(headers)
            data = {
                "is_free_tier": True,
                "limit_requests": 50,
                "limit_remaining_requests": 38,
                "rate_limit": {"requests": 20, "interval": "60s"},
                "echo": secret_tok,
            }
            return HttpTransportResponse(
                status_code=200, body=json.dumps({"data": data}), headers={}
            )

        spec = engine.catalog.get_provider("openrouter")
        assert spec is not None
        report = probe_provider_live_quota(
            spec,
            store=engine.store,
            secret_ref="secret://local_env/workspace/openrouter_api_key",
            secret_resolver=_FakeSecretResolver(secret_tok),
            http_transport=fake_get,
            now=now,
        )
        self.assertEqual(report["status"], "ok")
        self.assertNotIn(secret_tok, str(report))
        self.assertIn("User-Agent", seen_headers)
        row = engine.store.get_window("openrouter", "account", "openrouter", "free_rpd")
        assert row is not None
        self.assertEqual((row["source"], row["used_value"]), ("live_probe", 12))

    def test_scarcity_probe_guard_tpm_ramp_tier_unavailable_and_cell_parser(self) -> None:
        early = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
        late = datetime(2026, 1, 16, 7, 0, 0, tzinfo=UTC)
        engine = self._make_engine(early)
        scarce = _slot("synth_s", "google_gemini", "synth_alpha_20rpd")
        tight = _slot("synth_t", "google_gemini", "synth_tight_tpm")
        paid = _slot("synth_p", "google_gemini", "synth_paid_only")

        self.assertEqual(
            engine.check_admission(scarce, is_probe=True, now=early).reason,
            "scarce_rpd_probe_blocked",
        )
        self.assertEqual(
            engine.check_admission(tight, estimated_tokens=20000, now=early).reason,
            "tpm_limit_exceeded",
        )
        e_sig = engine.scarcity_and_utilization_signal(scarce, stakes="standard", now=early)
        l_sig = engine.scarcity_and_utilization_signal(scarce, stakes="standard", now=late)
        self.assertTrue(e_sig["is_scarce"])
        self.assertGreater(l_sig["effective_multiplier"], e_sig["effective_multiplier"])
        self.assertGreater(l_sig["late_window_boost"], 0.0)
        self.assertFalse(engine.check_admission(paid, now=early).admitted)
        fault = engine.record_call_result(
            tight,
            status_code=429,
            error_body="Quota exceeded, limit: 0",
            succeeded=False,
            now=early,
        )
        self.assertEqual(fault["classification"]["category"], "tier_unavailable")
        self.assertFalse(engine.check_admission(tight, now=early).admitted)
        self.assertEqual(parse_quota_cell_limit("7 / 14.4K"), 14400)
        self.assertIsNone(parse_quota_cell_limit("0 / Unlimited"))
        self.assertEqual(parse_quota_cell_limit("25 / 20"), 20)
        self.assertEqual(parse_quota_cell("1.07K / 250K"), (1070, 250000))
        self.assertIsNone(parse_quota_cell_limit("-"))

    def test_sqlite_catalog_guard_doctor_quota_and_bridges(self) -> None:
        with self.assertRaises(ValueError):
            RuntimeStateStore(db_path=Path("catalogs/runtime_state.sqlite"))
        args = build_unified_cli_parser().parse_args(["doctor", "--quota"])
        self.assertIn("--quota", doctor_argv(args))
        now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        engine = self._make_engine(now)
        doc_report: dict[str, Any] = {}
        attach_quota_doctor_report(doc_report, {"models": []}, engine=engine, now=now)
        self.assertFalse(doc_report["catalogs_mutated"])
        self.assertIn(
            "Provider | Model/Scope | Window", format_quota_table(doc_report["quota_engine"])
        )
        paid = _slot("synth_p", "google_gemini", "synth_paid_only")
        open_s = _slot("synth_b", "google_gemini", "synth_beta_500rpd")
        ctrl = TelemetryAdmissionController(quota_engine=engine, clock=now.timestamp)
        self.assertFalse(ctrl.admit(paid).admitted)
        ranked, headroom = rank_slots_with_compute_cloud(
            ["synth_p", "synth_b"], {"synth_p": paid, "synth_b": open_s}, quota_engine=engine
        )
        self.assertEqual((ranked[0], headroom["synth_p"]), ("synth_b", 0.0))
        with tempfile.TemporaryDirectory() as tmp:
            file_store = RuntimeStateStore(db_path=Path(tmp) / "state.sqlite")
            try:
                self.assertTrue((Path(tmp) / "state.sqlite").is_file())
            finally:
                file_store.close()


if __name__ == "__main__":
    unittest.main()
