"""Tests for paused slots, --variant sweeps, HTTP 402 parity, and dynamic routing."""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import adapters
from adapters import dogfood, eval_sweep, model_check, onboarding, transport
from adapters.eval_parts.metrics import extract_run_metric

from mprovenAI.harness import catalog_hygiene, code_checks, gates, validate
from mprovenAI.harness.catalog_hygiene_checks.curation import catalog_line_cap_check

VERDICT: dict[str, Any] = {
    **dict.fromkeys(
        ("mismatches", "unverified_claims", "scope_violations", "blocking_gate_ids"), []
    ),
    "verdict": "approved",
    "agreed": True,
    "confidence": 0.95,
    "plain_english_summary": "Draft aligns cleanly with the projected slice.",
}
SEC = {"adapters": [{"id": "local_env", "status": "active", "preference_rank": 1}]}


def _ok(text: str) -> transport.HttpTransportResponse:
    msg = {"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 20}}
    return transport.HttpTransportResponse(200, json.dumps(msg), {}, latency_ms=45)


def _rep(did: str, cid: str | None, *, d_err: Any = None, c_err: Any = None) -> dict[str, Any]:
    ok = d_err is None and c_err is None
    ch = None
    if cid is not None:
        ch = {"model_id": cid, "status": "error" if c_err else "ok", "error": c_err}
        ch["parsed_json"] = None if c_err else VERDICT
    return {
        "status": "ok" if ok else "blocked",
        "agreement_status": "agreed" if ok else "blocked",
        "drafter": {"model_id": did, "status": "error" if d_err else "ok", "error": d_err},
        "mismatch_checker": ch,
        "gates": {"passed": True, "failure_ids": []},
        "rl_trajectory_record": {"reward_signal": 0.99 if ok else -1.0},
    }


def _slot(mid: str, ep: str, *, local: bool = False, status: str = "planned") -> dict[str, Any]:
    return {
        "model_id": mid,
        "adapter_type": "ollama" if local else "openai_compatible",
        "endpoint_url": ep,
        "privacy_tier": "local_only" if local else "cloud_zero_retention",
        "secret_ref": None if local else f"secret://local_env/workspace/{mid}_key",
        "status": status,
    }


class TestPausedVariantsAndDynamicRouting(unittest.TestCase):
    """Verify paused status, Gemini slots, --variant, HTTP 402 parity, and dynamic routing."""

    def test_paused_schema_catalog_entries_and_gemini_family(self) -> None:
        m_cat, e1 = catalog_hygiene.load_catalog_payload(Path("catalogs/models.json"))
        c_cat, e2 = catalog_hygiene.load_catalog_payload(Path("catalogs/model_capabilities.json"))
        p_cat, e3 = catalog_hygiene.load_catalog_payload(Path("catalogs/onboarding_profiles.json"))
        self.assertEqual((e1, e2, e3), (None, None, None))
        assert m_cat is not None and c_cat is not None and p_cat is not None
        schema = validate.load_schema(Path("catalogs/schemas/models.json"))
        status_enum = schema["properties"]["models"]["items"]["properties"]["status"]["enum"]
        self.assertIn("paused", status_enum)
        self.assertEqual(validate.validate_payload(m_cat, schema), [])
        self.assertEqual(catalog_line_cap_check(Path(".")), [])
        by_id = {m["model_id"]: m for m in m_cat["models"]}
        paused = ("cloud_mistral_free", "cloud_sambanova_fast", "local_cpu_fast")
        self.assertEqual(
            [by_id[p]["status"] for p in (*paused, "local_gpu_reasoning")], ["paused"] * 4
        )
        self.assertNotEqual(by_id["local_gpu_default"]["status"], "paused")
        cap_ids = {c["model_id"] for c in c_cat["model_capabilities"]}
        profs = {p["profile_id"]: p for p in p_cat["profiles"]}
        ep = "https://generativelanguage.googleapis.com/v1beta/openai"
        g_ref = "secret://local_env/workspace/gemini_api_key"
        paused_gemini = {"cloud_gemini_free", "cloud_gemini_hydrogen"}
        for sid, up, tier in (
            ("cloud_gemini_free", "gemini-3.8-flash", "standard_balanced"),
            ("cloud_gemini_hydrogen", "gemini-4-hydrogen", "standard_balanced"),
            ("cloud_gemini_flash_lite", "gemini-3.5-flash-lite", "routine_local"),
        ):
            s = by_id[sid]
            want = "paused" if sid in paused_gemini else "planned"
            self.assertEqual(s["status"], want)
            self.assertEqual((s["upstream_model"], s["delegation_tier"]), (up, tier))
            self.assertEqual((s["endpoint_url"], s["secret_ref"]), (ep, g_ref))
            self.assertIn(sid, cap_ids)
            self.assertEqual(profs[f"models:{sid}"]["default_upstream_model"], up)

    def test_doctor_skips_paused_and_explicit_slot_override(self) -> None:
        probed: list[str] = []

        def probe(url: str, _h: Any, _t: int) -> transport.HttpTransportResponse:
            probed.append(url)
            return transport.HttpTransportResponse(200, '{"data":[{"id":"syn-local:1"}]}', {})

        cat = {
            "models": [
                _slot("loc_on", "http://localhost:11434/v1", local=True),
                _slot("loc_off", "http://localhost:22222/v1", local=True, status="paused"),
                _slot("cld_off", "https://p.invalid/v1", status="paused"),
            ]
        }
        doc = onboarding.run_runtime_doctor(
            cat, secrets_catalog=SEC, probe_transport=probe, env_getter=lambda _k: "k"
        )
        self.assertEqual(doc["ready_local_slots"], ["loc_on"])
        self.assertEqual(doc["paused_slots"], ["loc_off", "cld_off"])
        self.assertFalse(any("22222" in u for u in probed))
        txt = model_check.format_doctor_summary(doc)
        self.assertIn("Paused slots: 2 (paused: 2)", txt)
        self.assertIn("loc_off [paused]", model_check.format_doctor_summary(doc, show_paused=True))
        self.assertIn("Slots needing attention: none", txt)
        d1 = eval_sweep.discover_sweep_slots(
            "all", models_catalog=cat, secrets_catalog=SEC, probe_transport=probe
        )
        d2 = eval_sweep.discover_sweep_slots(
            "all", ("loc_off",), models_catalog=cat, secrets_catalog=SEC, probe_transport=probe
        )
        self.assertEqual((d1["selected_slots"], d2["selected_slots"]), (["loc_on"], ["loc_off"]))
        self.assertEqual(cat["models"][1]["status"], "paused")

    def test_variant_scheduling_override_and_scoreboard_label(self) -> None:
        v = ("ca=meta/llama-3.3-70b-instruct", "cb=gemma-4")
        cli = eval_sweep.build_eval_sweep_arg_parser().parse_args(
            ["--variant", v[0], "--variant", v[1]]
        )
        self.assertEqual(cli.variant, list(v))
        seen: list[tuple[str, Any]] = []
        sl = ["ca", "cb"]
        diags = [{"model_id": s, "resolved_secret_backend": "local_env"} for s in sl]
        doc_res = {
            "status": "ready_cloud_only",
            "ready": True,
            "ready_slots": sl,
            "ready_local_slots": [],
            "ready_cloud_slots": sl,
            "slot_diagnostics": diags,
            "usage_snapshot": {"snapshot_at_utc": "2026-01-01T00:00:00Z", "models": []},
        }

        def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
            seen.append((str(kw["drafter_slot_id"]), kw.get("drafter_overrides")))
            return _rep(str(kw["drafter_slot_id"]), str(kw["checker_slot_id"]))

        models = {"models": [_slot(s, "https://e.invalid/v1") for s in sl]}
        rep = eval_sweep.run_eval_sweep(
            variants=v,
            models_catalog=models,
            secrets_catalog={"adapters": []},
            doctor_runner=lambda *_a, **_k: doc_res,
            gate_loop_runner=fake_loop,
        )
        self.assertFalse(rep["catalogs_mutated"])
        self.assertIn("ca[meta/llama-3.3-70b-instruct]", rep["summary"]["by_slot"])
        self.assertIn("cb[gemma-4]", eval_sweep.format_actionable_scoreboard(rep))
        ov = dict(seen)
        self.assertEqual(ov["ca"]["upstream_model"], "meta/llama-3.3-70b-instruct")
        self.assertEqual(ov["cb"]["upstream_model"], "gemma-4")

    def test_http_402_fault_attribution_and_digest_429_parity(self) -> None:
        e402 = transport.classify_http_status_error(402, model_id="paid", safe_detail="credits")
        self.assertEqual((e402.failure_id, e402.status_code), ("billing_required", 402))
        self.assertEqual(gates.negative_framing_detector(e402.plain_english_guidance), [])
        job: dict[str, Any] = {"pass_index": 1, "tested_role": "drafter", "slot_id": "da"}
        job.update({"checker_slot_id": "cb", "case": {"case_id": "base"}})
        r_ok = extract_run_metric(job, _rep("da", "cb"))
        r_chk = extract_run_metric(job, _rep("da", "cb", c_err={"status_code": 402}))
        r_paid = extract_run_metric(
            {**job, "slot_id": "paid"}, _rep("paid", None, d_err={"status_code": 402})
        )
        self.assertEqual((r_chk["fault_owner"], r_paid["fault_owner"]), ("checker", "drafter"))
        self.assertEqual(r_paid["failure_reason"], "billing_required")
        summ = eval_sweep.summarize_sweep_results([r_ok, r_chk, r_paid])
        self.assertEqual(summ["by_slot"]["da"]["pass_rate"], 1.0)
        recs = "\n".join(eval_sweep.derive_actionable_recommendations(summ))
        self.assertIn("[BILLING_REQUIRED]", recs)
        m_cat, _ = catalog_hygiene.load_catalog_payload(Path("catalogs/models.json"))
        assert m_cat is not None
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "traj.jsonl"
            r429 = transport.HttpTransportResponse(429, "limit", {})
            res = model_check.run_drafter_checker_gate_loop(
                "JSON.",
                "INIT",
                drafter_slot_id="local_gpu_default",
                checker_slot_id="local_gpu_default",
                models_catalog=m_cat,
                expect_audit_verdict=True,
                trajectory_log_path=lp,
                http_transport=lambda *_a: r429,
            )
            self.assertIn("rate_limit_exceeded", res["rl_trajectory_record"]["failure_ids"])
            dig = eval_sweep.digest_trajectory_jsonl(lp)
            self.assertEqual(dig["summary"]["by_slot"]["local_gpu_default"]["rate_limit_hits"], 1)

    def test_feedback_routing_rotation_and_invariants(self) -> None:
        u_rows = [{"model_id": "heavy", "requests": 6}, {"model_id": "light", "requests": 1}]
        fb = {
            "slot_outcomes": {
                "heavy": {"pass_rate": 1.0, "health_status": "healthy", "sample_count": 6},
                "light": {"pass_rate": 0.95, "health_status": "healthy", "sample_count": 1},
                "rl": {"pass_rate": 1.0, "health_status": "rate_limited", "rate_limit_hits": 2},
                "paid": {"pass_rate": 0.0, "health_status": "billing_required"},
            },
            "observed_usage": {"models": u_rows},
        }
        ranked = model_check.rank_candidates_with_feedback(
            ["paid", "rl", "heavy", "light", "fresh"], fb
        )
        self.assertEqual(ranked, ["fresh", "light", "heavy", "rl", "paid"])
        self.assertIs(adapters.load_routing_feedback, model_check.load_routing_feedback)
        m_cat, _ = catalog_hygiene.load_catalog_payload(Path("catalogs/models.json"))
        assert m_cat is not None
        base = next(m for m in m_cat["models"] if m["model_id"] == "local_gpu_default")
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "routing_feedback.json"
            fp.write_text(json.dumps(fb), encoding="utf-8")
            self.assertIsNotNone(model_check.load_routing_feedback(fp))
            self.assertIsNone(model_check.load_routing_feedback(Path(tmp) / "absent.json"))
            slots = ("heavy", "light", "paid")
            mini = {"models": [{**base, "model_id": s, "upstream_model": f"{s}:1"} for s in slots]}
            usage = {
                "snapshot_at_utc": "2026-01-01T00:00:00Z",
                "scope": "workspace",
                "remaining_budget_usd": 10.0,
                "period_budget_usd": 10.0,
                "models": [{"model_id": s, "health_status": "healthy"} for s in slots],
            }
            calls = iter([_ok("Clean draft."), _ok(json.dumps(VERDICT))])
            out = model_check.run_drafter_checker_gate_loop(
                "Draft.",
                "INIT",
                models_catalog=mini,
                usage_snapshot=usage,
                routing_feedback_path=fp,
                expect_audit_verdict=True,
                http_transport=lambda *_a: next(calls),
            )
            self.assertTrue(out["routing_feedback_applied"])
            self.assertEqual(out["drafter"]["model_id"], "light")
            self.assertEqual(out["mismatch_checker"]["model_id"], "heavy")
            summary = model_check.format_model_check_summary(out)
            self.assertIn("Routing:", summary)
            self.assertIn("feedback=applied", summary)
            ws = Path(tmp) / "ws"
            ws.mkdir()
            (ws / "a.txt").write_text("hi\n", encoding="utf-8")
            p = [{"path": "a.txt", "action": "replace", "old_text": "hi", "new_text": "yo"}]
            dr = {"plan": "ok", "patches": p, "routing_feedback_applied": True}
            co: dict[str, Any] = {"status": "ok", "agreement_status": "agreed"}
            co.update({"gates": {"passed": True}, "routing": {"routing_feedback_applied": True}})
            df = dogfood.run_dogfood_builder_loop(
                "Edit.",
                ws,
                dry_run=True,
                external_workspace=True,
                drafter_callback=lambda _c: dr,
                verification_runner=lambda *_a, **_k: {"passed": True, "summary": "ok"},
                checker_loop_runner=lambda *_a, **_k: co,
            )
            self.assertTrue(df["routing_feedback_applied"])
            self.assertIn("Routing feedback: applied", dogfood.format_dogfood_summary(df))
        self._assert_module_invariants()

    def _assert_module_invariants(self) -> None:
        globs = (
            *Path("adapters/eval_parts").glob("*.py"),
            *Path("adapters/model_check_parts").glob("*.py"),
        )
        extra = (
            "onboarding_parts/discovery.py",
            "transport_parts/status.py",
            "dogfood_parts/context.py",
            "dogfood_parts/loop.py",
        )
        touched = [
            p for p in (*globs, *(Path("adapters") / e for e in extra)) if p.name != "evaluation.py"
        ]
        for path in touched:
            lines = path.read_text(encoding="utf-8").splitlines()
            cap = 200 if path.name == "feedback_routing.py" else 350
            self.assertLessEqual(len(lines), cap, f"{path} has {len(lines)} > {cap}")
            ast.parse("\n".join(lines), filename=str(path))
        self.assertLessEqual(len(Path(__file__).read_text(encoding="utf-8").splitlines()), 300)
        self.assertEqual(code_checks.complexity_cap_check(touched, max_complexity=10), [])
        self.assertEqual(code_checks.module_boundary_check(Path(".")), [])
        self.assertEqual(code_checks.sandbox_boundary_check(Path(".")), [])
