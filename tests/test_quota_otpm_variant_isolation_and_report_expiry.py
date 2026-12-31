"""Synthetic regressions for OTPM 429s, variant isolation, ghost pools, and report expiry."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.contracts import build_model_request_from_catalog
from adapters.quota import (
    peek_slot_cooldown_detail,
    reset_shared_governor,
    resolve_quota_state_path,
    run_governed_http,
)
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.classifier import _extract_header_reset, classify_quota_fault
from adapters.quota_engine.clock_resets import to_iso_utc
from adapters.quota_engine.compat_bridge import reset_shared_quota_engine
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.report import build_quota_report_payload, format_quota_table
from adapters.quota_engine.sqlite_store import RuntimeStateStore, blank_window_row
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.headers import header_reset_delay, parse_quota_headers
from adapters.quota_parts.policy import AimdPolicy
from adapters.quota_parts.state import load_quota_state
from adapters.transport_parts.constants import HttpTransportResponse

_PATTERNS = (
    "x-ratelimit-limit-*",
    "x-ratelimit-remaining-*",
    "x-ratelimit-reset-*",
    "retry-after",
)
_GROQ_EP = "https://api.groq.com/openai/v1"


class _FixedClock:
    def __init__(self, epoch: float = 1_767_110_400.0) -> None:
        self.now = float(epoch)

    def __call__(self) -> float:
        return self.now


def _synth_groq_slot() -> dict[str, Any]:
    return {
        "model_id": "synth_groq_base_slot",
        "adapter_type": "openai_compatible_http",
        "provider": "groq",
        "endpoint_url": _GROQ_EP,
        "upstream_model": "synth_groq_base_model",
        "rpm_limit": 30,
        "tpm_limit": 8000,
        "status": "active",
    }


class TestQuotaOtpmClassifierVariantIsolationAndReportExpiry(unittest.TestCase):
    """Verify OTPM 429 safety, variant fault scoping, ghost pool pruning, and report expiry."""

    @staticmethod
    def _reset_globals() -> None:
        reset_shared_governor(None)
        reset_shared_quota_engine(None)
        resolve_quota_state_path().unlink(missing_ok=True)

    def setUp(self) -> None:
        self._reset_globals()
        self.addCleanup(self._reset_globals)

    def _mem_engine(self, now_dt: datetime) -> UnifiedQuotaEngine:
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(),
            store=RuntimeStateStore(db_path=":memory:"),
            clock=lambda: now_dt,
        )
        self.addCleanup(eng.store.close)
        return eng

    def test_groq_otpm_429_preserves_open_rpd_and_learns_token_limit(self) -> None:
        now = datetime(2026, 12, 30, 16, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        slot = _synth_groq_slot()
        hdrs = {
            "x-ratelimit-limit-requests": "100",
            "x-ratelimit-remaining-requests": "95",
            "x-ratelimit-reset-requests": "2h59m",
        }
        body = (
            "Request too large for model `synth_groq_otpm_model` on output tokens per minute "
            "(OTPM): Limit 1000, Requested 1743, please reduce your message size."
        )
        self.assertIsNone(_extract_header_reset(hdrs, now))
        exhausted_hdrs = {**hdrs, "x-ratelimit-remaining-requests": "0"}
        self.assertIsNotNone(_extract_header_reset(exhausted_hdrs, now))

        res = eng.record_call_result(
            slot,
            upstream_model="synth_groq_otpm_model",
            status_code=429,
            headers=hdrs,
            error_body=body,
            succeeded=False,
            now=now,
        )
        cls = res["classification"]
        assert cls is not None
        self.assertEqual(cls["category"], "short_window_exhausted")
        self.assertEqual(cls["window_name"], "tpm")
        self.assertEqual(cls["learned_limit"], 1000)
        self.assertLessEqual(cls["retry_after_seconds"], 60)

        rpd = eng.store.get_window("groq", "model", "synth_groq_otpm_model", "rpd")
        assert rpd is not None
        self.assertEqual((rpd["limit_value"], rpd["used_value"]), (100, 5))
        self.assertIsNone(rpd["blocked_until_utc"])

        report = build_quota_report_payload(eng, {"models": [slot]}, now=now)
        rpd_rows = [
            r
            for r in report["rows"]
            if r["scope_key"] == "synth_groq_otpm_model" and r["window_name"] == "rpd"
        ]
        self.assertEqual(len(rpd_rows), 1)
        self.assertEqual(rpd_rows[0]["status"], "open")

        quota = eng.catalog.resolve("groq", "synth_groq_otpm_model")
        ra_ok = classify_quota_fault(
            status_code=429,
            error_body=body,
            headers={**hdrs, "retry-after": "90"},
            effective_quota=quota,
            now=now,
        )
        self.assertEqual(ra_ok.retry_after_seconds, 90)
        ra_capped = classify_quota_fault(
            status_code=429,
            error_body=body,
            headers={**hdrs, "retry-after": "7200"},
            effective_quota=quota,
            now=now,
        )
        self.assertLessEqual(ra_capped.retry_after_seconds, 60)
        long_open = classify_quota_fault(
            status_code=429,
            error_body="Daily quota limit reached",
            headers=hdrs,
            effective_quota=quota,
            now=now,
        )
        self.assertIsNone(long_open.blocked_until_utc)

    def test_variant_429_through_run_governed_http_isolates_base_slot_and_avoids_69m_lock(
        self,
    ) -> None:
        now = datetime(2026, 12, 30, 16, 0, 0, tzinfo=UTC)
        clock = _FixedClock(now.timestamp())
        slot = _synth_groq_slot()
        variant_model = "synth_org/synth_variant_otpm"
        policy = AimdPolicy(1, 0.5, 1, 4, 30, _PATTERNS)
        hdrs = {
            "x-ratelimit-limit-requests": "100",
            "x-ratelimit-remaining-requests": "95",
            "x-ratelimit-reset-requests": "1h09m",
        }
        body = (
            "Request too large for model synth_org/synth_variant_otpm on output tokens per "
            "minute (OTPM): Limit 1000, Requested 1743"
        )
        parsed = parse_quota_headers(hdrs, _PATTERNS, now=now)
        self.assertEqual(header_reset_delay(parsed, policy, clock()), 30.0)
        self.assertEqual(
            header_reset_delay({**parsed, "retry_after_seconds": 18}, policy, clock()), 18.0
        )

        with tempfile.TemporaryDirectory() as tmp:
            gov = QuotaGovernor(policy, state_path=Path(tmp) / "quota.json", clock=clock)
            eng = self._mem_engine(now)
            reset_shared_governor(gov)
            reset_shared_quota_engine(eng)

            var_req = build_model_request_from_catalog(
                slot, {"phase": "INIT"}, upstream_model_override=variant_model
            )
            run_governed_http(var_req, lambda: HttpTransportResponse(429, body, hdrs, 25))

            # Single Quota Authority: zero split-brain 429 cooldowns stored in legacy governor.
            self.assertEqual(gov.status()["slot_cooldowns"], [])
            tpm_row = eng.store.get_window("groq", "model", variant_model, "tpm")
            assert tpm_row is not None
            self.assertEqual((tpm_row["limit_value"], tpm_row["source"]), (1000, "learned_429"))

            base_rem, base_key, base_scope = peek_slot_cooldown_detail(
                slot, governor=gov, quota_engine=eng
            )
            self.assertEqual((base_rem, base_key, base_scope), (0.0, "", ""))

            var_rem, _var_key, _var_scope = peek_slot_cooldown_detail(
                slot, governor=gov, quota_engine=eng, upstream_model_override=variant_model
            )
            self.assertGreater(var_rem, 0.0)
            self.assertLessEqual(var_rem, 60.0)

    def test_load_quota_state_prunes_ghost_per_model_pools_and_keeps_account_wide_pools(
        self,
    ) -> None:
        doc: dict[str, Any] = {
            "version": 1,
            "buckets": {},
            "pools": {
                "google_gemini:shared_project": {"concurrency": 1, "cooldown_until": 99999.0},
                "pool|google_gemini|generativelanguage.googleapis.com|abc": {"concurrency": 1},
                "pool|groq|api.groq.com|def": {"concurrency": 1, "cooldown_until": 99999.0},
                "pool|zai|api.z.ai|ghi": {"concurrency": 1},
                "pool|local_gpu|localhost|open": {"concurrency": 1},
                "nvidia_nim:shared_account": {"concurrency": 2},
                "pool|openrouter|openrouter.ai|jkl": {"concurrency": 2},
                "pool|cloudflare_workers_ai|api.cloudflare.com|mno": {"concurrency": 2},
                "pool|cohere|api.cohere.com|pqr": {"concurrency": 2},
            },
            "slot_cooldowns": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quota_state.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            loaded = load_quota_state(path)
            self.assertEqual(
                set(loaded["pools"]),
                {
                    "nvidia_nim:shared_account",
                    "pool|openrouter|openrouter.ai|jkl",
                    "pool|cloudflare_workers_ai|api.cloudflare.com|mno",
                    "pool|cohere|api.cohere.com|pqr",
                },
            )
            gov = QuotaGovernor(AimdPolicy(1, 0.5, 1, 4, 30, _PATTERNS), state_path=path)
            self.assertEqual({p["pool_key"] for p in gov.status()["pools"]}, set(loaded["pools"]))

    def test_build_quota_report_payload_auto_resets_expired_uncataloged_variant_rows(self) -> None:
        past = datetime(2026, 12, 30, 15, 58, 0, tzinfo=UTC)
        now = datetime(2026, 12, 30, 16, 10, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        past_iso = to_iso_utc(past) or ""
        rpm_row = blank_window_row(
            "groq", "model", "synth_uncataloged_variant", "rpm", limit=30, now_iso=past_iso
        )
        rpm_row["used_value"] = 1
        rpm_row["reset_at_utc"] = past_iso
        rpm_row["blocked_until_utc"] = to_iso_utc(past + timedelta(minutes=1))
        eng.store.upsert_window(rpm_row)

        custom_row = blank_window_row(
            "synth_custom_vendor",
            "model",
            "synth_custom_variant",
            "custom_burst",
            limit=5,
            now_iso=past_iso,
        )
        custom_row["used_value"] = 5
        custom_row["reset_at_utc"] = past_iso
        custom_row["blocked_until_utc"] = past_iso
        eng.store.upsert_window(custom_row)

        payload = build_quota_report_payload(eng, {"models": []}, now=now, local_tz=UTC)
        by_key = {(r["provider"], r["scope_key"], r["window_name"]): r for r in payload["rows"]}

        rpm_view = by_key[("groq", "synth_uncataloged_variant", "rpm")]
        self.assertEqual(rpm_view["used_value"], 0)
        self.assertEqual(rpm_view["status"], "open")
        self.assertNotIn("0s (15:58", rpm_view["reset_countdown_local"])

        custom_view = by_key[("synth_custom_vendor", "synth_custom_variant", "custom_burst")]
        self.assertEqual(custom_view["used_value"], 0)
        self.assertEqual(custom_view["status"], "open")
        self.assertIsNone(custom_view["reset_at_utc"])
        self.assertEqual(custom_view["reset_countdown_local"], "-")

        table = format_quota_table(payload)
        self.assertNotIn("1/30 | 0s (15:58", table)
        self.assertIn("0/30", table)

    def test_proof_a_billing_url_past_char_200_in_429_otpm_preserves_short_window(self) -> None:
        now = datetime(2026, 12, 30, 16, 0, 0, tzinfo=UTC)
        eng = self._mem_engine(now)
        slot = _synth_groq_slot()
        otpm_json = json.dumps(
            {
                "error": {
                    "message": (
                        "Request too large for model `synth_org/synth_free_chat` in workspace "
                        "`tenant-placeholder-00000000000000` service tier `on_demand` on output "
                        "tokens per minute (OTPM): Limit 1000, Requested 1205, please reduce "
                        "your message size and try again. Need more tokens? Upgrade your tier at "
                        "https://provider.invalid/settings/billing"
                    ),
                    "type": "tokens",
                    "code": "rate_limit_exceeded",
                }
            }
        )
        self.assertGreater(len(otpm_json), 200)
        self.assertGreater(otpm_json.index("https://provider.invalid/settings/billing"), 200)

        quota = eng.catalog.resolve("groq", "synth_org/synth_free_chat")
        fault = classify_quota_fault(
            status_code=429,
            error_body=otpm_json,
            headers={
                "x-ratelimit-limit-requests": "1000",
                "x-ratelimit-remaining-requests": "990",
                "x-ratelimit-reset-requests": "2h",
            },
            effective_quota=quota,
            now=now,
        )
        self.assertEqual(fault.category, "short_window_exhausted")
        self.assertEqual(fault.learned_limit, 1000)
        self.assertFalse(fault.tier_unavailable)

        rec = eng.record_call_result(
            slot,
            upstream_model="synth_org/synth_free_chat",
            status_code=429,
            error_body=otpm_json,
            succeeded=False,
            now=now,
        )
        assert rec["classification"] is not None
        self.assertEqual(rec["classification"]["category"], "short_window_exhausted")
        self.assertFalse(rec["classification"]["tier_unavailable"])
        self.assertIsNone(
            eng.store.get_window("groq", "model", "synth_org/synth_free_chat", "tier_access")
        )
        self.assertTrue(
            eng.check_admission(
                slot,
                upstream_model="synth_org/synth_free_chat",
                now=now + timedelta(seconds=65),
            ).admitted
        )

        # HTTP 402 and Z.ai code 1113 balance exhaustion still classify as tier_unavailable=True.
        f402 = classify_quota_fault(
            status_code=402,
            error_body='{"error":{"message":"Payment required for this endpoint"}}',
            headers=None,
            effective_quota=quota,
            now=now,
        )
        self.assertEqual(f402.category, "tier_unavailable")
        self.assertTrue(f402.tier_unavailable)

        zai_quota = eng.catalog.resolve("zai", "synth_zai_chat")
        zai_1113 = classify_quota_fault(
            status_code=429,
            error_body=(
                '{"error":{"code":"1113",'
                '"message":"Insufficient balance or no resource package. Please recharge."}}'
            ),
            headers=None,
            effective_quota=zai_quota,
            now=now,
        )
        self.assertEqual(zai_1113.category, "tier_unavailable")
        self.assertTrue(zai_1113.tier_unavailable)

        billing_only = classify_quota_fault(
            status_code=429,
            error_body="Account billing setup required before calling this model.",
            headers=None,
            effective_quota=quota,
            now=now,
        )
        self.assertEqual(billing_only.category, "tier_unavailable")
        self.assertTrue(billing_only.tier_unavailable)


if __name__ == "__main__":
    unittest.main()
