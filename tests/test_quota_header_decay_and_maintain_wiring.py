"""Synthetic tests for PR #159: quota headers, cooldown decay, and maintain wiring."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.cli import run_unified_cli
from adapters.contracts import AdapterTransportError, ModelInvocationRequest
from adapters.eval_parts.scoring.digest import (
    build_routing_feedback_snapshot,
    summarize_sweep_results,
)
from adapters.onboarding_parts.model_health import ModelHealthRequest, maintain_model_slots
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.quota_parts.admission_policy import AdmissionPolicy
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.headers import DAILY_QUOTA_CAP_SCOPE
from adapters.quota_parts.integration import execute_governed_http
from adapters.quota_parts.policy import AimdPolicy
from adapters.transport_parts.constants import HttpTransportResponse
from adapters.transport_parts.status import classify_http_status_error

_PAT = ("x-ratelimit-limit-*", "x-ratelimit-remaining-*", "x-ratelimit-reset-*", "retry-after")


class _SynthClock:
    def __init__(self, now: float = 50_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _slot(slot_id: str, **ovr: Any) -> dict[str, Any]:
    return {
        "model_id": slot_id,
        "provider": "synth-prov-alpha",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-alpha.invalid/v1",
        "upstream_model": "synth-org/synth-alpha-7b",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "secret_ref": "secret://local_env/workspace/synth_key_a",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 2048,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 800,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "tpm_limit": 100000,
        "timeout_seconds": 30,
        "status": "active",
        **ovr,
    }


def _req(model_entry: dict[str, Any]) -> ModelInvocationRequest:
    return ModelInvocationRequest(
        model_id=str(model_entry["model_id"]),
        adapter_type="openai_compatible",
        projected_slice={"phase": "INIT"},
        projected_prompt="{}",
        endpoint_url=str(model_entry["endpoint_url"]),
        provider=str(model_entry["provider"]),
        secret_ref=str(model_entry["secret_ref"]),
        rpm_limit=int(model_entry["rpm_limit"]),
        tpm_limit=int(model_entry["tpm_limit"]),
    )


def _keys(slot: dict[str, Any]) -> tuple[str, str]:
    p, ep, sec = slot["provider"], slot["endpoint_url"], slot["secret_ref"]
    return (
        derive_bucket_key(provider=p, endpoint_url=ep, secret_ref=sec, quota_bucket_key=None),
        derive_pool_key(provider=p, endpoint_url=ep, secret_ref=sec, quota_pool_key=None),
    )


def _write_state(path: Path, bkey: str, pkey: str, entry: dict[str, Any]) -> None:
    doc = {
        "version": 1,
        "buckets": {bkey: dict(entry)},
        "pools": {pkey: dict(entry)},
        "slot_cooldowns": {},
    }
    path.write_text(json.dumps(doc), encoding="utf-8")


def _gov(path: Path, clock: _SynthClock) -> QuotaGovernor:
    return QuotaGovernor(AimdPolicy(1, 0.5, 1, 4, 30, _PAT), state_path=path, clock=clock)


class TestTransportHeaderCaptureAndShortResetGuard(unittest.TestCase):
    """Verify rate-limit header capture on errors and short-window daily-cap suppression."""

    def test_429_transport_error_preserves_rate_limit_headers_and_strips_blocked(self) -> None:
        raw = {
            "Authorization": "Bearer secret-token-value",
            "Cookie": "session=hidden-cookie",
            "Set-Cookie": "sid=hidden-sid",
            "X-API-Key": "hidden-api-key",
            "Retry-After": "14",
            "X-RateLimit-Remaining-Requests": "0",
            "X-RateLimit-Reset-Requests": "14s",
        }
        err = classify_http_status_error(
            429,
            model_id="synth-slot-hdr",
            safe_detail="Rate limit reached",
            retry_after_seconds=14,
            response_headers=raw,
        )
        self.assertEqual(err.response_headers.get("Retry-After"), "14")
        self.assertEqual(err.response_headers.get("X-RateLimit-Remaining-Requests"), "0")
        lowered = {k.lower() for k in err.response_headers}
        for blocked in ("authorization", "cookie", "set-cookie", "x-api-key"):
            self.assertNotIn(blocked, lowered)

        clock, slot = _SynthClock(10_000.0), _slot("synth-slot-hdr")
        with tempfile.TemporaryDirectory() as tmp:
            gov = _gov(Path(tmp) / "quota.json", clock)

            def _raise() -> HttpTransportResponse:
                raise err

            with self.assertRaises(AdapterTransportError) as raised:
                execute_governed_http(_req(slot), _raise, governor=gov)
            obs = raised.exception.quota_observation
            assert obs is not None
            self.assertEqual(
                (obs["quota_source"], obs["retry_after_seconds"]), ("provider_header", 14)
            )
            row = gov.status()["pools"][0]
            self.assertEqual(
                (row["quota_source"], row["cooldown_seconds"]), ("provider_header", 14.0)
            )

    def test_short_provider_reset_header_prevents_false_daily_quota_lockout(self) -> None:
        clock, slot = _SynthClock(12_000.0), _slot("synth-slot-short")
        with tempfile.TemporaryDirectory() as tmp:
            gov = _gov(Path(tmp) / "quota.json", clock)
            body = json.dumps({"error": {"message": "Free-tier quota exceeded, retry shortly"}})
            hdrs = {"Retry-After": "12", "X-RateLimit-Reset-Requests": "12s"}
            execute_governed_http(
                _req(slot), lambda: HttpTransportResponse(429, body, hdrs, 10), governor=gov
            )
            row = gov.status()["pools"][0]
            self.assertEqual(row["quota_source"], "provider_header")
            self.assertIsNone(row["quota_cap_scope"])
            self.assertEqual(row["cooldown_seconds"], 12.0)


class TestBoundedCooldownDecayAndSingleModelIsolation(unittest.TestCase):
    """Verify persisted lockout decay, header_reset_until trap fix, and variant 429 isolation."""

    def test_persisted_daily_and_multi_429_lockouts_decay_and_reprobe_single_flight(self) -> None:
        clock, slot = _SynthClock(100_000.0), _slot("synth-slot-decay")
        bkey, pkey = _keys(slot)
        pol = AdmissionPolicy(
            single_429_max_lockout_seconds=300.0,
            multi_429_max_lockout_seconds=900.0,
            daily_quota_reprobe_interval_seconds=1800.0,
            reprobe_max_in_flight=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "quota.json"
            entry: dict[str, Any] = {
                "concurrency": 1,
                "cooldown_until": clock.now + 86_400.0,
                "header_reset_until": 0.0,
                "quota_source": "catalog_fallback",
                "consecutive_pressure": 3,
                "quota_cap_scope": DAILY_QUOTA_CAP_SCOPE,
            }
            _write_state(sp, bkey, pkey, entry)
            gov = _gov(sp, clock)
            self.assertLessEqual(gov.status()["pools"][0]["cooldown_seconds"], 1800.0)
            adm = TelemetryAdmissionController(governor=gov, policy=pol, clock=clock)
            blk = adm.admit(slot)
            self.assertFalse(blk.admitted)
            self.assertLessEqual(blk.remaining_seconds, 1800.0)
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertLessEqual(saved["pools"][pkey]["cooldown_until"] - clock.now, 1800.0)

            clock.now += 1801.0
            p1 = adm.admit(slot)
            self.assertTrue(p1.admitted and p1.is_reprobe and p1.recommended_concurrency == 1)
            with adm.lease(slot, decision=p1):
                p2 = adm.admit(slot)
                self.assertEqual((p2.admitted, p2.reason), (False, "reprobe_in_flight"))
            obs = {"quota_source": "provider_header", "retry_after_seconds": 25}
            gov.record_pressure(bkey, obs, rpm_limit=30, tpm_limit=100000, pool_key=pkey)
            self.assertEqual(adm.admit(slot).remaining_seconds, 25.0)
            clock.now += 26.0
            self.assertTrue(adm.admit(slot).is_reprobe)
            adm.record_outcome(slot, latency_ms=110, succeeded=True)
            rec = adm.admit(slot)
            self.assertEqual((rec.admitted, rec.is_reprobe), (True, False))

            header_wait = {
                **entry,
                "cooldown_until": clock.now + 43_933.0,
                "header_reset_until": clock.now + 43_933.0,
                "headroom_reset_at": clock.now + 43_933.0,
                "quota_source": "provider_header",
                "quota_cap_scope": DAILY_QUOTA_CAP_SCOPE,
                "consecutive_pressure": 2,
            }
            _write_state(sp, bkey, pkey, header_wait)
            gov_h = _gov(sp, clock)
            self.assertGreaterEqual(gov_h.status()["pools"][0]["cooldown_seconds"], 43_000.0)
            blocked_h = TelemetryAdmissionController(governor=gov_h, policy=pol, clock=clock).admit(
                slot
            )
            self.assertFalse(blocked_h.admitted)
            self.assertGreaterEqual(blocked_h.remaining_seconds, 43_000.0)
            clock.now += 1801.0
            still_h = TelemetryAdmissionController(governor=gov_h, policy=pol, clock=clock).admit(
                slot
            )
            self.assertFalse(still_h.admitted)
            self.assertGreaterEqual(still_h.remaining_seconds, 42_000.0)

            multi = {
                **entry,
                "cooldown_until": clock.now + 7200.0,
                "quota_cap_scope": None,
                "consecutive_pressure": 4,
            }
            _write_state(sp, bkey, pkey, multi)
            gov_m = _gov(sp, clock)
            self.assertLessEqual(gov_m.status()["pools"][0]["cooldown_seconds"], 900.0)
            dec_m = TelemetryAdmissionController(governor=gov_m, policy=pol, clock=clock).admit(
                slot
            )
            self.assertFalse(dec_m.admitted)
            self.assertLessEqual(dec_m.remaining_seconds, 900.0)

    def test_expired_header_reset_until_clears_even_with_consecutive_pressure(self) -> None:
        clock, slot = _SynthClock(200_000.0), _slot("synth-slot-trap")
        bkey, pkey = _keys(slot)
        with tempfile.TemporaryDirectory() as tmp:
            sp = Path(tmp) / "quota.json"
            trapped: dict[str, Any] = {
                "concurrency": 1,
                "cooldown_until": clock.now - 10.0,
                "header_reset_until": clock.now + 5000.0,
                "headroom_reset_at": clock.now - 120.0,
                "quota_source": "provider_header",
                "consecutive_pressure": 3,
            }
            _write_state(sp, bkey, pkey, trapped)
            gov = _gov(sp, clock)
            self.assertEqual(gov.status()["pools"][0]["cooldown_seconds"], 0.0)
            pol = AdmissionPolicy(stale_header_grace_seconds=60.0)
            self.assertTrue(
                TelemetryAdmissionController(governor=gov, policy=pol, clock=clock)
                .admit(slot)
                .admitted
            )
            saved = json.loads(sp.read_text(encoding="utf-8"))
            self.assertEqual(saved["pools"][pkey]["header_reset_until"], 0.0)
            self.assertEqual(saved["pools"][pkey]["consecutive_pressure"], 0)

    def test_single_model_429_and_400_keep_pool_siblings_eligible(self) -> None:
        clock, slot = _SynthClock(250_000.0), _slot("synth-slot-shared")
        with tempfile.TemporaryDirectory() as tmp:
            gov = _gov(Path(tmp) / "quota.json", clock)
            msg = "Per-model rate limit reached for this model; try another model"
            body = json.dumps({"error": {"message": msg}})
            execute_governed_http(
                _req(slot),
                lambda: HttpTransportResponse(429, body, {"Retry-After": "45"}, 12),
                governor=gov,
            )
            row = gov.status()["pools"][0]
            self.assertEqual((row["pressure_count"], row["cooldown_seconds"]), (0, 0.0))
            adm = TelemetryAdmissionController(governor=gov, clock=clock)
            s429 = adm.record_outcome(
                slot,
                upstream_model="synth-org/hot-variant",
                succeeded=False,
                status_code=429,
                rate_limited=True,
                error_detail="Model is currently rate-limited; try another model",
            )
            s400 = adm.record_outcome(
                slot,
                upstream_model="synth-org/no-tools-variant",
                succeeded=False,
                status_code=400,
                error_detail="Tool calling is not supported by this model",
            )
            self.assertEqual((s429, s400), ("variant", "variant"))
            self.assertFalse(adm.admit(slot, upstream_model="synth-org/hot-variant").admitted)
            self.assertFalse(adm.admit(slot, upstream_model="synth-org/no-tools-variant").admitted)
            sib = _slot("synth-slot-sibling", upstream_model="synth-org/healthy-sibling")
            self.assertTrue(adm.admit(sib).admitted)


class TestMaintainTraceWiringAndRecency(unittest.TestCase):
    """Verify CLI maintain trace wiring, per-slot timestamps, and intermittent timeout guards."""

    def _setup_workspace(self, root: Path) -> tuple[str, str]:
        dest, schemas = root / "catalogs" / "models", root / "catalogs" / "schemas"
        dest.mkdir(parents=True)
        schemas.mkdir(parents=True)
        shutil.copyfile(Path("catalogs/models/01_core_slots.json"), dest / "01_core_slots.json")
        shutil.copyfile(Path("catalogs/schemas/models.json"), schemas / "models.json")
        doc = json.loads((dest / "01_core_slots.json").read_text(encoding="utf-8"))
        active = [str(m["model_id"]) for m in doc["models"] if m.get("status") != "paused"]
        (root / "ledger").mkdir(exist_ok=True)
        return active[0], active[1]

    def test_digest_emits_per_slot_last_failure_and_success_timestamps(self) -> None:
        runs = [
            {
                "slot_id": "synth-slot-ts",
                "status": "blocked",
                "agreement_status": "blocked",
                "failure_reason": "model_unavailable",
                "timestamp_utc": "2026-12-20T08:00:00Z",
                "reward_signal": -1.0,
            },
            {
                "slot_id": "synth-slot-ts",
                "status": "ok",
                "agreement_status": "agreed",
                "verdict_valid": True,
                "latency_ms": 120,
                "timestamp_utc": "2026-12-26T10:00:00Z",
                "reward_signal": 1.0,
            },
        ]
        snap = build_routing_feedback_snapshot(
            summarize_sweep_results(runs), now_utc="2026-12-26T12:00:00Z"
        )
        out = snap["slot_outcomes"]["synth-slot-ts"]
        self.assertEqual(out["last_failure_at_utc"], "2026-12-20T08:00:00Z")
        self.assertEqual(out["last_success_at_utc"], "2026-12-26T10:00:00Z")

    def test_cli_maintain_wires_eval_traces_suppresses_healthy_and_pauses_chronic(self) -> None:
        now_dt = datetime.now(UTC)
        recent = (now_dt - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale = (now_dt - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sa, sb = self._setup_workspace(root)
            qdoc = {
                "version": 1,
                "buckets": {},
                "slot_cooldowns": {f"bucket|{sa}": {"pressure_count": 3, "cooldown_until": 0}},
            }
            (root / "ledger" / "quota_state.json").write_text(json.dumps(qdoc), encoding="utf-8")
            outcomes: dict[str, dict[str, Any]] = {
                sa: {
                    "model_id": sa,
                    "last_failure_at_utc": recent,
                    "failure_counts": {"model_unavailable": 3},
                },
                sb: {
                    "model_id": sb,
                    "last_failure_at_utc": recent,
                    "failure_counts": {"billing_required": 2},
                },
            }
            fb: dict[str, Any] = {"snapshot_at_utc": recent, "slot_outcomes": outcomes}
            (root / "ledger" / "routing_feedback.json").write_text(json.dumps(fb), encoding="utf-8")
            trace = {
                "selected_model_id": sa,
                "step_name": "eval_benchmark_case_1",
                "status": "reviewed",
                "timestamp_utc": recent,
                "checker_evaluation": {"agreement_status": "agreed", "gate_passed": True},
            }
            (root / "ledger" / "eval_traces.jsonl").write_text(
                json.dumps(trace) + "\n", encoding="utf-8"
            )
            buf, mod = io.StringIO(), "adapters.onboarding_parts.model_health"
            with (
                patch(f"{mod}._probe_slot_models", return_value=[]),
                patch(f"{mod}.maybe_discover_cloud_models", return_value=None),
                patch(f"{mod}.inspect_local_ollama_roster_hygiene", return_value=None),
                redirect_stdout(buf),
            ):
                rc = run_unified_cli(
                    ["maintain", "--workspace", str(root), "--no-prompt", "--json"]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertFalse(payload["catalogs_mutated"])
            self.assertEqual([p["model_id"] for p in payload["proposals"]], [sb])
            supp = {s["model_id"]: s["reason"] for s in payload["suppressed_proposals"]}
            self.assertEqual(supp.get(sa), "recent_healthy_passes")

            (root / "ledger" / "eval_traces.jsonl").unlink()
            outcomes[sa]["last_failure_at_utc"] = stale
            outcomes[sb]["failure_counts"] = {"provider_timeout": 3}
            (root / "ledger" / "routing_feedback.json").write_text(json.dumps(fb), encoding="utf-8")
            rep = maintain_model_slots(
                ModelHealthRequest(workspace_root=root, repeat_threshold=1, now=now_dt.timestamp()),
                local_discovery={"any_reachable": False, "discovered_models": []},
            )
            self.assertEqual(rep["proposals"], [])
            self.assertGreaterEqual(rep["repeat_threshold"], 2)
            supp2 = {s["model_id"]: s["reason"] for s in rep["suppressed_proposals"]}
            self.assertEqual(supp2.get(sa), "stale_evidence_outside_window")
            self.assertEqual(supp2.get(sb), "intermittent_timeout_isolated")


if __name__ == "__main__":
    unittest.main()
