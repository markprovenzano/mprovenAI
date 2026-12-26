"""Deterministic unit tests for async eval sweep, scoreboard, and routing feedback."""

from __future__ import annotations

import ast
import io
import json
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import adapters
from adapters.eval_sweep import (
    build_eval_cases,
    build_routing_feedback_snapshot,
    derive_actionable_recommendations,
    digest_trajectory_jsonl,
    discover_sweep_slots,
    format_actionable_scoreboard,
    main,
    run_eval_sweep,
    summarize_sweep_results,
    write_routing_feedback_json,
)

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    sandbox_boundary_check,
)
from mprovenAI.harness.gates import negative_framing_detector

VALID_VERDICT: dict[str, Any] = {
    "verdict": "approved",
    "agreed": True,
    "mismatches": [],
    "unverified_claims": [],
    "scope_violations": [],
    "blocking_gate_ids": [],
    "confidence": 0.95,
    "plain_english_summary": "Draft aligns cleanly with the projected slice.",
}


def _fake_doctor(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {
        "status": "ready_local_and_cloud",
        "ready": True,
        "ready_slots": ["local_a", "local_b", "cloud_a", "cloud_b"],
        "ready_local_slots": ["local_a", "local_b"],
        "ready_cloud_slots": ["cloud_a", "cloud_b"],
        "slot_diagnostics": [
            {"model_id": "cloud_a", "resolved_secret_backend": "local_env"},
            {"model_id": "cloud_b", "resolved_secret_backend": "bitwarden"},
        ],
        "usage_snapshot": {"snapshot_at_utc": "2026-01-01T00:00:00Z", "models": []},
        "catalogs_mutated": False,
    }


def _fake_models() -> dict[str, Any]:
    return {
        "models": [
            {"model_id": "local_a", "secret_ref": None},
            {"model_id": "local_b", "secret_ref": None},
            {"model_id": "cloud_a", "secret_ref": "secret://local_env/workspace/a_key"},
            {"model_id": "cloud_b", "secret_ref": "secret://local_env/workspace/b_key"},
        ]
    }


def _make_run(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "slot_id": slot_id,
        "case_id": "baseline",
        "status": "ok",
        "agreement_status": "agreed",
        "verdict_valid": True,
        "latency_ms": 320,
        "input_tokens": 50,
        "output_tokens": 80,
        "rate_limited": False,
        "failure_reason": None,
        "reward_signal": 0.99,
    }
    return {**base, **overrides}


def _make_report(drafter_id: str, checker_id: str, step_name: str, **opts: Any) -> dict[str, Any]:
    lat, out_tok = int(opts.get("latency_ms", 120)), int(opts.get("output_tokens", 180))
    rl, verdict = bool(opts.get("rate_limited", False)), opts.get("verdict", VALID_VERDICT)
    status = "blocked" if rl or verdict is None else "ok"
    agreement = "blocked" if status == "blocked" else "agreed"
    t_status = "blocked" if status == "blocked" else "reviewed"
    total_ms = lat + 60
    err = {"failure_id": "rate_limit_exceeded", "status_code": 429} if rl else None
    return {
        "status": status,
        "agreement_status": agreement,
        "drafter": {
            "model_id": drafter_id,
            "status": "error" if rl else "ok",
            "latency_ms": lat,
            "input_tokens": 90,
            "output_tokens": out_tok,
            "error": err,
        },
        "mismatch_checker": {
            "model_id": checker_id,
            "status": "ok",
            "latency_ms": 60,
            "parsed_json": verdict,
        },
        "gates": {"passed": not rl, "hit_count": 0, "hits": [], "failure_ids": []},
        "metrics": {
            "total_latency_ms": total_ms,
            "input_tokens": 140,
            "output_tokens": out_tok + 40,
        },
        "rl_trajectory_record": {
            "harness_id": "dev",
            "step_name": step_name,
            "phase_before": "DRAFT_AND_CHECK",
            "phase_after": "REVIEWED" if t_status == "reviewed" else None,
            "status": t_status,
            "reward_signal": -1.0 if status == "blocked" else 0.98,
            "goal_complexity": "standard",
            "selected_model_id": drafter_id,
            "failure_ids": ["rate_limit_exceeded"] if rl else [],
            "latency_ms": total_ms,
            "input_tokens": 140,
            "output_tokens": out_tok + 40,
            "total_tokens": 180 + out_tok,
            "checker_evaluation": {
                "drafter_model_id": drafter_id,
                "checker_model_id": checker_id,
                "agreement_status": agreement,
                "gate_passed": not rl,
                "gate_hit_count": 0,
                "drafter_latency_ms": lat,
                "checker_latency_ms": 60,
                "total_latency_ms": total_ms,
            },
        },
        "catalogs_mutated": False,
    }


class TestEvalSweep(unittest.TestCase):
    """Verify concurrency, serialization, catalog cases, digestion, CLI, and gates."""

    def test_cloud_parallelism_and_local_vram_serialization(self) -> None:
        state = {"local_active": 0, "local_max": 0, "cloud_active": 0, "cloud_max": 0}
        guard = threading.Lock()
        cloud_barrier = threading.Barrier(2, timeout=2.0)

        def fake_loop(_prompt: str, _input: str, **kw: Any) -> dict[str, Any]:
            self.assertTrue(kw["expect_audit_verdict"])
            drafter, checker = str(kw["drafter_slot_id"]), str(kw["checker_slot_id"])
            key = (
                "local"
                if (drafter.startswith("local_") or checker.startswith("local_"))
                else "cloud"
            )
            with guard:
                state[f"{key}_active"] += 1
                state[f"{key}_max"] = max(state[f"{key}_max"], state[f"{key}_active"])
            try:
                time.sleep(0.03) if key == "local" else cloud_barrier.wait()
            finally:
                with guard:
                    state[f"{key}_active"] -= 1
            return _make_report(drafter, checker, str(kw["step_name"]))

        report = run_eval_sweep(
            passes=1,
            max_concurrency=4,
            models_catalog=_fake_models(),
            secrets_catalog={"adapters": []},
            doctor_runner=_fake_doctor,
            gate_loop_runner=fake_loop,
        )
        self.assertEqual((report["status"], report["catalogs_mutated"]), ("ok", False))
        self.assertEqual(state["local_max"], 1)
        self.assertGreaterEqual(state["cloud_max"], 2)
        self.assertEqual(report["total_runs"], 4)

    def test_multi_pass_rotate_checker_and_thread_safe_trajectory_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "trajectories.jsonl"
            seen_checkers: set[str] = set()
            guard = threading.Lock()

            def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
                drafter, checker = str(kw["drafter_slot_id"]), str(kw["checker_slot_id"])
                with guard:
                    seen_checkers.add(checker)
                return _make_report(drafter, checker, str(kw["step_name"]))

            report = run_eval_sweep(
                scope="cloud",
                passes=2,
                rotate_checker=True,
                max_concurrency=4,
                trajectory_log_path=log_path,
                models_catalog=_fake_models(),
                secrets_catalog={"adapters": []},
                doctor_runner=_fake_doctor,
                gate_loop_runner=fake_loop,
            )
            self.assertEqual(report["total_runs"], 4)
            self.assertEqual(seen_checkers, {"cloud_a", "cloud_b"})
            lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 4)
            self.assertTrue(all("selected_model_id" in json.loads(line) for line in lines))

    def test_dynamic_roles_and_skills_cases_from_real_catalogs(self) -> None:
        roles_cat, r_err = load_catalog_payload(Path("catalogs/roles.json"))
        skills_cat, s_err = load_catalog_payload(Path("catalogs/skills.json"))
        self.assertIsNone(r_err)
        self.assertIsNone(s_err)
        assert roles_cat is not None and skills_cat is not None
        known_roles = {str(r["role_id"]) for r in roles_cat["roles"]}
        non_core_skills = {
            str(s["skill_id"]) for s in skills_cat["skills"] if not bool(s.get("is_core", False))
        }
        cases = build_eval_cases(include_roles=True, include_skills=True, max_cases=5)
        self.assertEqual(len(cases), 5)
        role_ids = {c["role_id"] for c in cases if c["role_id"]}
        skill_ids = {c["skill_id"] for c in cases if c["skill_id"]}
        self.assertTrue(role_ids and role_ids.issubset(known_roles))
        self.assertTrue(skill_ids and skill_ids.issubset(non_core_skills))
        for case in cases:
            self.assertEqual(negative_framing_detector(case["prompt"]), [])
            self.assertEqual(negative_framing_detector(case["checker_prompt"]), [])

    def test_digest_only_routing_feedback_tagging_and_catalog_write_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "traj.jsonl"
            records = [
                _make_report("slot_fast", "slot_chk", "eval_baseline", latency_ms=400)[
                    "rl_trajectory_record"
                ],
                _make_report("slot_fast", "slot_chk", "eval_baseline", latency_ms=420)[
                    "rl_trajectory_record"
                ],
                _make_report(
                    "slot_bloat", "slot_chk", "eval_role_scoped_code_worker", output_tokens=900
                )["rl_trajectory_record"],
                _make_report(
                    "slot_rl", "slot_chk", "eval_skill_structured_diff_review", rate_limited=True
                )["rl_trajectory_record"],
                _make_report("slot_drift", "slot_chk", "eval_baseline", verdict=None)[
                    "rl_trajectory_record"
                ],
            ]
            log_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
            digest = digest_trajectory_jsonl(log_path)
            self.assertEqual((digest["status"], digest["total_runs"]), ("ok", 5))
            self.assertIn("scoped_code_worker", digest["summary"]["by_role"])
            self.assertIn("structured-diff-review", digest["summary"]["by_skill"])
            fb = build_routing_feedback_snapshot(digest["summary"], now_utc="2026-01-01T00:00:00Z")
            self.assertTrue(fb["slot_outcomes"]["slot_rl"]["rate_limited"])
            self.assertEqual(fb["slot_outcomes"]["slot_rl"]["health_status"], "rate_limited")
            self.assertEqual(fb["observed_usage"]["total_requests"], 5)
            recs_text = "\n".join(derive_actionable_recommendations(digest["summary"]))
            for tag in ("[FAST+RELIABLE]", "[TOKEN_BLOAT]", "[RATE_LIMITED]", "[VERDICT_DRIFT]"):
                self.assertIn(tag, recs_text)
            with self.assertRaises(ValueError):
                write_routing_feedback_json(fb, Path("catalogs/feedback.json"))
            with self.assertRaises(ValueError):
                run_eval_sweep(trajectory_log_path=Path("catalogs/blocked.jsonl"))

    def test_scoreboard_redaction_positive_framing_and_cli_modes(self) -> None:
        bad_run = _make_run(
            "slot_bad",
            status="blocked",
            agreement_status="blocked",
            verdict_valid=False,
            latency_ms=1800,
            output_tokens=720,
            rate_limited=True,
            failure_reason=f"leak {'Bearer ' + 'A' * 24} user@example.com",
            reward_signal=-1.0,
        )
        summary = summarize_sweep_results([_make_run("slot_ok"), bad_run])
        card = format_actionable_scoreboard(
            {
                "elapsed_ms": 512,
                "summary": summary,
                "recommendations": derive_actionable_recommendations(summary),
                "trajectory_log_path": "ledger/trajectories.jsonl",
            }
        )
        self.assertNotIn("A" * 24, card)
        self.assertNotIn("user@example.com", card)
        self.assertEqual(negative_framing_detector(card), [])
        self.assertIn("=== mprovenAI Eval Sweep Scoreboard ===", card)

        with tempfile.TemporaryDirectory() as tmp:
            log_path, fb_path = Path(tmp) / "t.jsonl", Path(tmp) / "fb.json"
            rec = _make_report("cloud_a", "cloud_b", "eval_baseline")["rl_trajectory_record"]
            log_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(
                    ["--digest-only", str(log_path), "--feedback-out", str(fb_path), "--json"]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["feedback_output_path"], str(fb_path.resolve()))
            self.assertTrue(fb_path.exists())
            self.assertIs(adapters.run_eval_sweep, run_eval_sweep)

    def test_discovery_scope_and_architectural_guardrails(self) -> None:
        disc = discover_sweep_slots(
            scope="cloud",
            explicit_slots=("cloud_b", "missing_slot"),
            models_catalog=_fake_models(),
            secrets_catalog={"adapters": []},
            doctor_runner=_fake_doctor,
        )
        self.assertEqual(
            (disc["selected_slots"], disc["skipped_slots"]), (["cloud_b"], ["missing_slot"])
        )
        eval_paths = [*Path("adapters/eval_parts").glob("*.py"), Path("adapters/eval_sweep.py")]
        for py_path in eval_paths:
            lines = py_path.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 350, f"{py_path} exceeded 350 lines ({len(lines)})")
            ast.parse("\n".join(lines), filename=str(py_path))
        self.assertEqual(complexity_cap_check(eval_paths), [])
        self.assertEqual(module_boundary_check(Path(".")), [])
        self.assertEqual(sandbox_boundary_check(Path(".")), [])


if __name__ == "__main__":
    unittest.main()
