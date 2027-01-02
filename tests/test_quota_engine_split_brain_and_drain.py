"""End-to-end regressions for per-model split-brain isolation and live CLI multi-wave drain."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.cli import build_unified_cli_parser
from adapters.contracts import ModelInvocationRequest
from adapters.drain import handle_drain
from adapters.drain.execution.modes import _default_calibrate, _default_work
from adapters.quota import (
    reset_shared_governor,
    resolve_quota_state_path,
    run_governed_http,
    shared_governor,
)
from adapters.quota_engine import (
    RuntimeStateStore,
    UnifiedQuotaEngine,
    load_provider_quotas_catalog,
    reset_shared_quota_engine,
    shared_quota_engine,
)
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.transport_parts.constants import HttpTransportResponse

_GEM = "https://generativelanguage.googleapis.com/v1beta/openai"
_NIM = "https://integrate.api.nvidia.com/v1"
_AT = "openai_compatible_http"


def _req(
    sid: str,
    prov: str,
    ep: str,
    model: str,
    *,
    bucket_key: str | None = None,
) -> ModelInvocationRequest:
    return ModelInvocationRequest(
        sid,
        _AT,
        {"step": "synth"},
        "Reply OK.",
        provider=prov,
        endpoint_url=ep,
        upstream_model=model,
        quota_bucket_key=bucket_key,
    )


def _slot(
    sid: str,
    prov: str,
    ep: str,
    model: str,
    *,
    bucket_key: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "model_id": sid,
        "adapter_type": _AT,
        "provider": prov,
        "endpoint_url": ep,
        "upstream_model": model,
        "status": "active",
    }
    return {**row, "quota_bucket_key": bucket_key} if bucket_key else row


def _http(code: int, body: str) -> HttpTransportResponse:
    return HttpTransportResponse(status_code=code, body=body, headers={})


class QuotaEngineSplitBrainAndDrainTests(unittest.TestCase):
    @staticmethod
    def _clear_shared() -> None:
        reset_shared_governor(None)
        resolve_quota_state_path().unlink(missing_ok=True)

    def setUp(self) -> None:
        self._clear_shared()
        self.addCleanup(self._clear_shared)

    def test_google_429_blocks_only_model_a_and_preserves_account_wide_nim(self) -> None:
        # Both unkeyed and explicit-bucket-keyed per_model Google Gemini siblings stay isolated.
        for suffix, bk_a, bk_b in (
            ("unkeyed", None, None),
            ("keyed", "google_gemini:synth_gem_a_keyed", "google_gemini:synth_gem_b_keyed"),
        ):
            self._clear_shared()
            req_a = _req(
                f"synth_gem_a_{suffix}", "google_gemini", _GEM, f"synth_a_{suffix}", bucket_key=bk_a
            )
            slot_a = _slot(
                f"synth_gem_a_{suffix}", "google_gemini", _GEM, f"synth_a_{suffix}", bucket_key=bk_a
            )
            slot_b = _slot(
                f"synth_gem_b_{suffix}", "google_gemini", _GEM, f"synth_b_{suffix}", bucket_key=bk_b
            )
            run_governed_http(req_a, lambda: _http(429, "Daily quota exceeded"))
            ctrl = TelemetryAdmissionController(governor=shared_governor())
            dec_a, dec_b = ctrl.admit(slot_a), ctrl.admit(slot_b)
            self.assertFalse(dec_a.admitted)
            self.assertTrue(dec_b.admitted)
            self.assertFalse(
                any("google_gemini" in p["pool_key"] for p in shared_governor().status()["pools"])
            )
            self.assertFalse(
                shared_quota_engine().check_admission("google_gemini", f"synth_a_{suffix}").admitted
            )
            self.assertTrue(
                shared_quota_engine().check_admission("google_gemini", f"synth_b_{suffix}").admitted
            )

        # Account-wide providers (nvidia_nim) keep full shared account-level pool protection.
        run_governed_http(
            _req("synth_nim_a", "nvidia_nim", _NIM, "synth_nm_a"),
            lambda: _http(429, "Rate limited"),
        )
        ctrl = TelemetryAdmissionController(governor=shared_governor())
        self.assertFalse(
            ctrl.admit(_slot("synth_nim_b", "nvidia_nim", _NIM, "synth_nm_b")).admitted
        )

    def test_handle_drain_default_cli_multi_wave_no_double_count_and_projection(self) -> None:
        clock = [datetime(2026, 1, 16, 4, 0, 0, tzinfo=UTC)]
        eng = UnifiedQuotaEngine(
            catalog=load_provider_quotas_catalog(),
            store=RuntimeStateStore(db_path=":memory:"),
            clock=lambda: clock[0],
        )
        self.addCleanup(eng.store.close)
        reset_shared_quota_engine(eng)
        models = {
            "models": [
                _slot("synth_loc", "local_gpu", "http://localhost:11434/v1", "synth_loc_m"),
                _slot("synth_gem_a", "google_gemini", _GEM, "synth_gem_alpha"),
                _slot("synth_gem_b", "google_gemini", _GEM, "synth_gem_beta"),
            ]
        }
        tids: set[int] = set()
        lock = threading.Lock()

        def fake_eval(item: Mapping[str, Any], **_kw: Any) -> Mapping[str, Any]:
            with lock:
                tids.add(threading.get_ident())
            time.sleep(0.01)
            is_a = item["slot_id"] == "synth_gem_a"
            if is_a:
                eng.record_call_result(
                    "google_gemini",
                    "synth_gem_alpha",
                    status_code=200,
                    total_tokens=50,
                    now=clock[0],
                )
            with lock:
                clock[0] = datetime(2026, 1, 16, 12, 0, 0, tzinfo=UTC)
            return {
                "succeeded": True,
                "status_code": 200,
                "total_tokens": 50,
                "trials_recorded": 1,
                "already_recorded": is_a,
            }

        args = build_unified_cli_parser().parse_args(
            ["drain", "--for", "8h", "--mode", "calibrate", "--no-prompt", "--json"]
        )
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = handle_drain(
                    args,
                    engine=eng,
                    models_catalog=models,
                    eval_hook=fake_eval,
                    warehouse_projector=lambda: {"rows_ingested": 3},
                    reports_dir=Path(tmp),
                )
            self.assertEqual(rc, 0)
            metrics = json.loads(buf.getvalue())["metrics"]
            self.assertEqual(metrics["waves_executed"], 1)
            self.assertGreaterEqual(metrics["concurrent_batches_executed"], 1)
            self.assertEqual(metrics["warehouse_trials_projected"], 3)
            self.assertGreaterEqual(len(tids), 2)
            rpd_a = eng.store.get_window("google_gemini", "model", "synth_gem_alpha", "rpd")
            rpd_b = eng.store.get_window("google_gemini", "model", "synth_gem_beta", "rpd")
            assert rpd_a is not None and rpd_b is not None
            self.assertEqual((rpd_a["used_value"], rpd_b["used_value"]), (1, 1))

    def test_default_calibrate_and_work_mark_already_recorded(self) -> None:
        item = {"slot_id": "synth_gem_a", "provider": "google_gemini", "upstream_model": "synth_a"}
        fake_sweep = {"runs": [{"status": "ok", "total_tokens": 42, "estimated_cost_usd": 0.0}]}
        fake_gate = {
            "status": "ok",
            "drafter": {"input_tokens": 10, "output_tokens": 20, "estimated_cost_usd": 0.0},
        }
        with patch("adapters.eval_sweep.run_eval_sweep", return_value=fake_sweep):
            cal = _default_calibrate(item, None, {"models": []}, None, None)
        with patch(
            "adapters.model_check_parts.gate_loop.run_drafter_checker_gate_loop",
            return_value=fake_gate,
        ):
            wrk = _default_work(item, None, {"models": []}, None)
        self.assertTrue(cal["already_recorded"])
        self.assertTrue(wrk["already_recorded"])


if __name__ == "__main__":
    unittest.main()
