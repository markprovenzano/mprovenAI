"""NVIDIA NIM candidate slots, multi-hunk replace, skill eval, and variant isolation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.patcher import apply_patch_set, rollback_workspace_snapshot
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.scheduling.cases import build_eval_cases
from adapters.eval_parts.scoring.digest import (
    digest_trajectory_jsonl,
    write_routing_feedback_json,
)
from adapters.model_check_parts.evaluation import evaluate_drafter_checker_gates

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.catalog_hygiene_checks.curation import catalog_line_cap_check
from mprovenAI.harness.validate import evaluate_step_decision, load_schema, validate_payload

NIM_SLOTS = {
    "cloud_nvidia_nim_minimax_m3_1_flash": ("minimaxai/minimax-m3.1-flash", "standard_balanced"),
    "cloud_nvidia_nim_nemotron_3_5_lightning_30b_a3b": (
        "nvidia/nemotron-3.5-lightning-30b-a3b",
        "routine_local",
    ),
}
_ENDPOINT = "https://integrate.api.nvidia.com/v1"
_SECRET = "secret://local_env/workspace/nvidia_nim_api_key"
_VERDICT = {
    "verdict": "approved",
    "agreed": True,
    "mismatches": [],
    "unverified_claims": [],
    "scope_violations": [],
    "blocking_gate_ids": [],
    "confidence": 0.9,
    "plain_english_summary": "Draft aligns cleanly with the slice.",
}


def _load(rel: str) -> dict[str, Any]:
    data, err = load_catalog_payload(Path(rel))
    if err or not isinstance(data, dict):
        raise AssertionError(err or rel)
    return data


def _rep(path: str, old: str, new: str) -> dict[str, str]:
    return {"path": path, "action": "replace", "old_text": old, "new_text": new}


def _traj(slot: str, step: str, status: str, agreement: str) -> dict[str, Any]:
    reviewed = status == "reviewed"
    return {
        "harness_id": "dev",
        "step_name": step,
        "phase_before": "INIT",
        "phase_after": "EXECUTE",
        "status": status,
        "reward_signal": 1.0 if reviewed else -1.0,
        "goal_complexity": "standard",
        "selected_model_id": slot,
        "failure_ids": [],
        "checker_evaluation": {
            "drafter_model_id": slot,
            "checker_model_id": "cloud_groq_openai_gpt_oss_120b",
            "agreement_status": agreement,
            "gate_passed": reviewed,
            "gate_hit_count": 0,
        },
    }


class FleetMultihunkAndVariantIsolationTests(unittest.TestCase):
    """Cover NIM catalog slots, sequential replaces, skill schema, and variant digests."""

    def test_nvidia_nim_candidate_slots_share_endpoint_and_pass_gates(self) -> None:
        models, caps = _load("catalogs/models.json"), _load("catalogs/model_capabilities.json")
        profiles = _load("catalogs/onboarding_profiles.json")
        for payload, schema in (
            (models, "catalogs/schemas/models.json"),
            (caps, "catalogs/schemas/model_capabilities.json"),
            (profiles, "catalogs/schemas/onboarding_profiles.json"),
        ):
            self.assertEqual(validate_payload(payload, load_schema(Path(schema))), [])
        self.assertEqual(catalog_line_cap_check(Path(".")), [])
        by_id = {item["model_id"]: item for item in models["models"]}
        cap_ids = {item["model_id"] for item in caps["model_capabilities"]}
        profile_ids = {item["entity_id"] for item in profiles["profiles"]}
        self.assertEqual(by_id["cloud_mistral_mistral_small_latest"]["status"], "paused")
        for slot_id, (upstream, tier) in NIM_SLOTS.items():
            slot = by_id[slot_id]
            self.assertEqual(slot["endpoint_url"], _ENDPOINT)
            self.assertEqual(slot["secret_ref"], _SECRET)
            self.assertEqual(slot["upstream_model"], upstream)
            self.assertEqual(slot["delegation_tier"], tier)
            expected = "paused" if slot_id == "cloud_nvidia_nim_minimax_m3_1_flash" else "planned"
            self.assertEqual(slot["status"], expected)
            self.assertIn(slot_id, cap_ids)
            self.assertIn(slot_id, profile_ids)
        shard = Path("catalogs/models/04_nvidia_nim_candidate_slots.json")
        self.assertIn(
            "cloud_nvidia_nim_nemotron_3_5_lightning_30b_a3b", shard.read_text(encoding="utf-8")
        )
        retired = json.loads(Path("catalogs/models_retired.json").read_text(encoding="utf-8"))
        self.assertIsInstance(retired.get("retired_models"), list)
        kept = Path("catalogs/models/03_cloud_provider_slots.json").read_text(encoding="utf-8")
        self.assertIn("cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b", kept)
        self.assertIn("cloud_zai_glm_4_5_flash", kept)

    def test_sequential_multihunk_replace_rollback_and_mixed_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, original = Path(tmp), "VALUE = 1\nBETA = 2\n"
            (root / ".git").mkdir()
            target = root / "app.py"
            target.write_text(original, encoding="utf-8")
            applied = apply_patch_set(
                root,
                [
                    _rep("app.py", "VALUE = 1\n", "VALUE = 2\n"),
                    _rep("app.py", "VALUE = 2\n", "VALUE = 3\n"),
                    _rep("app.py", "BETA = 2\n", "BETA = 8\n"),
                ],
            )
            self.assertTrue(applied.applied, applied.violations)
            self.assertEqual(applied.changed_files, ("app.py",))
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 3\nBETA = 8\n")
            self.assertTrue(rollback_workspace_snapshot(applied.snapshot))
            self.assertEqual(target.read_text(encoding="utf-8"), original)
            missed = apply_patch_set(
                root,
                [_rep("app.py", "VALUE = 1\n", "VALUE = 2\n"), _rep("app.py", "MISSING\n", "X\n")],
            )
            self.assertFalse(missed.applied)
            self.assertTrue(missed.retryable)
            mixed = apply_patch_set(
                root,
                [
                    {"path": "app.py", "action": "write", "content": "nope\n"},
                    _rep("app.py", "VALUE = 1\n", "VALUE = 9\n"),
                ],
            )
            deleted = apply_patch_set(
                root,
                [
                    _rep("app.py", "VALUE = 1\n", "VALUE = 4\n"),
                    {"path": "app.py", "action": "delete"},
                ],
            )
            self.assertFalse(mixed.applied and deleted.applied)
            self.assertTrue(mixed.retryable and deleted.retryable)
            self.assertTrue(any("duplicate target path" in item for item in mixed.violations))
            protected = apply_patch_set(root, [_rep(".git/config", "a", "b")])
            self.assertFalse(protected.retryable)
            self.assertEqual(target.read_text(encoding="utf-8"), original)

    def test_adversarial_challenge_prompt_passes_step_decision_gate(self) -> None:
        cases = build_eval_cases(include_skills=True, max_cases=30)
        adv = next(case for case in cases if case.get("skill_id") == "adversarial-challenge")
        self.assertIn("phase_delta", adv["prompt"])
        self.assertIn("artifacts_added", adv["prompt"])
        self.assertIn("handoff_summary", adv["prompt"])
        self.assertNotIn("outcome", adv["prompt"])
        self.assertTrue(adv["expect_step_decision"])
        payload = {
            "phase_delta": "adversarial_review",
            "artifacts_added": ["challenge-note"],
            "handoff_summary": "Candidate output aligns with the projected slice.",
            "disagreement_flags": [
                {
                    "source": "projected_slice",
                    "summary": "Prerequisite stays aligned with the recorded goal.",
                    "severity": "low",
                    "requires_ratchet": False,
                }
            ],
        }
        self.assertEqual(evaluate_step_decision(payload)["status"], "valid")
        gates = evaluate_drafter_checker_gates(
            {"status": "ok", "parsed_json": payload, "output_text": ""},
            None,
            expect_step_decision=True,
        )
        self.assertEqual(gates["failure_ids"], [])
        legacy = {
            "outcome": "approved",
            "artifacts": ["note"],
            "handoff_summary": "Review complete with affirmative findings.",
        }
        legacy_gates = evaluate_drafter_checker_gates(
            {"status": "ok", "parsed_json": legacy, "output_text": ""},
            None,
        )
        self.assertIn("schema_extra_field", legacy_gates["failure_ids"])

    def test_variant_digest_keeps_base_slot_pass_rate_isolated(self) -> None:
        slot = "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b"
        base = _traj(slot, "eval_baseline_structured_handoff", "reviewed", "agreed")
        variant = _traj(slot, "eval_variant_eval_baseline_structured_handoff", "blocked", "blocked")
        schema = load_schema(Path("catalogs/schemas/rl_trajectory_record.json"))
        self.assertEqual(validate_payload(base, schema), [])
        self.assertEqual(validate_payload(variant, schema), [])
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "trajectories.jsonl"
            log_path.write_text(
                json.dumps(base) + "\n" + json.dumps(variant) + "\n", encoding="utf-8"
            )
            digest = digest_trajectory_jsonl(log_path)
            outcomes = digest["routing_feedback"]["slot_outcomes"]
            self.assertEqual(
                (outcomes[slot]["pass_rate"], outcomes[slot]["sample_count"]), (1.0, 1)
            )
            self.assertNotIn(f"{slot}[eval_variant]", outcomes)
            self.assertEqual(digest["excluded_variant_runs"], 1)
            included = digest_trajectory_jsonl(log_path, include_variants=True)
            included_slots = included["routing_feedback"]["slot_outcomes"]
            self.assertEqual(included_slots[slot]["pass_rate"], 1.0)
            self.assertEqual(included_slots[f"{slot}[eval_variant]"]["pass_rate"], 0.0)
            saved = write_routing_feedback_json(
                digest["routing_feedback"], Path(tmp) / "routing_feedback.json"
            )
            stored = json.loads(Path(saved).read_text(encoding="utf-8"))
            self.assertEqual(stored["slot_outcomes"][slot]["pass_rate"], 1.0)
            self.assertEqual(stored["slot_outcomes"][slot]["sample_count"], 1)

    def test_variant_sweep_prefixes_step_name(self) -> None:
        seen: list[str] = []

        def fake_loop(_prompt: str, _text: str, **kw: Any) -> dict[str, Any]:
            seen.append(str(kw["step_name"]))
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "drafter": {
                    "status": "ok",
                    "model_id": "cloud_a",
                    "latency_ms": 4,
                    "input_tokens": 2,
                    "output_tokens": 3,
                },
                "mismatch_checker": {
                    "status": "ok",
                    "model_id": "cloud_a",
                    "parsed_json": _VERDICT,
                },
                "gates": {"passed": True, "failure_ids": []},
                "metrics": {"total_latency_ms": 4, "input_tokens": 2, "output_tokens": 3},
                "rl_trajectory_record": {"reward_signal": 1.0, "step_name": kw["step_name"]},
            }

        report = run_eval_sweep(
            variants=["cloud_a=alt-upstream"],
            models_catalog={"models": [{"model_id": "cloud_a", "status": "planned"}]},
            secrets_catalog={"adapters": []},
            doctor_runner=lambda *_a, **_k: {
                "status": "ready_cloud",
                "ready_local_slots": [],
                "ready_cloud_slots": ["cloud_a"],
                "slot_diagnostics": [],
                "usage_snapshot": None,
            },
            gate_loop_runner=fake_loop,
        )
        self.assertEqual(seen, ["eval_variant_eval_baseline_structured_handoff"])
        slots = report["routing_feedback"]["slot_outcomes"]
        self.assertIn("cloud_a[alt-upstream]", slots)
        self.assertNotIn("cloud_a", slots)
