"""Unit and opt-in live tests for dynamic routing, CLI checker overrides, and gate loop."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters import (
    REDACTED_SECRET_PLACEHOLDER,
    EnvSecretResolver,
    HttpTransportResponse,
    build_default_secret_resolver_registry,
    resolve_drafter_and_checker_slots,
    run_drafter_checker_gate_loop,
)
from adapters.model_check import main as model_check_cli_main

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    module_size_cap_check,
    scan_text_for_secrets,
    static_security_scan,
)
from mprovenAI.harness.routing import load_models_catalog, load_routers_catalog, select_route
from mprovenAI.harness.runtime_policy import RL_TRAJECTORY_SCHEMA_PATH, verify_telemetry_redaction
from mprovenAI.harness.validate import build_step_decision, load_schema, validate_payload


def _load_json(path: str) -> dict[str, Any]:
    data, err = load_catalog_payload(Path(path))
    if err is not None or data is None:
        raise AssertionError(f"failed to load catalog {path}: {err}")
    return data


def _catalog_sha256_snapshot() -> dict[str, str]:
    """Capture SHA-256 digests of every JSON catalog under catalogs/."""
    return {
        str(p): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path("catalogs").rglob("*.json"))
    }


def _make_chat_response(
    content: str,
    *,
    prompt_tokens: int = 80,
    completion_tokens: int = 35,
    latency_ms: int = 24,
) -> HttpTransportResponse:
    return HttpTransportResponse(
        status_code=200,
        body=json.dumps(
            {
                "choices": [{"message": {"content": content}}],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                },
            }
        ),
        headers={"Content-Type": "application/json"},
        latency_ms=latency_ms,
    )


class TestDynamicAttributeRoutingWithoutStaticAllowlists(unittest.TestCase):
    """Verify dynamic tier/capability routing and automatic discovery of new models."""

    def test_routers_catalog_omits_static_target_slot_allowlists(self) -> None:
        """deterministic_rule_router selection rules rely on tiers rather than static slot lists."""
        routers, errs = load_routers_catalog()
        self.assertEqual(errs, [])
        det_router = next(r for r in routers if r["router_id"] == "deterministic_rule_router")
        for rule in det_router["selection_rules"]:
            self.assertEqual(
                rule["target_slots"],
                [],
                f"rule {rule['rule_id']} must avoid static target_slots allowlists",
            )
            self.assertTrue(
                rule.get("target_delegation_tiers"),
                f"rule {rule['rule_id']} requires target_delegation_tiers",
            )

    def test_newly_onboarded_synthetic_model_routes_and_falls_back_without_router_edits(
        self,
    ) -> None:
        """Adding a synthetic model in memory makes it routable and fallback-eligible cleanly."""
        models, m_errs = load_models_catalog()
        routers, r_errs = load_routers_catalog()
        self.assertEqual(m_errs, [])
        self.assertEqual(r_errs, [])
        det_router = next(r for r in routers if r["router_id"] == "deterministic_rule_router")

        template = next(m for m in models if m["delegation_tier"] == "standard_balanced")
        synthetic_new = {
            **template,
            "model_id": "synthetic_future_onboarded_slot",
            "provider": "synthetic_provider",
            "endpoint_url": "https://synthetic.example.internal/v1",
            "upstream_model": "synthetic-future-v1",
            "fallback_chain": [],
            "delegation_tier": "standard_balanced",
            "privacy_tier": "cloud_zero_retention",
            "tier": "balanced",
            "eval_priors": {
                "schema_adherence_rate": 0.99,
                "gate_pass_rate": 0.98,
                "sample_count": 10,
                "last_evaluated_at": None,
            },
            "rl_prior_weight": 0.9,
            "status": "active",
            "description": "Synthetic future model onboarded strictly in memory.",
        }
        planned_existing = [{**m, "status": "planned"} for m in models]
        augmented_models = [*planned_existing, synthetic_new]

        # 1. With all existing slots planned, active-only routing selects the brand-new slot.
        active_decision = select_route(
            models=augmented_models,
            router=det_router,
            goal={"complexity": "standard", "delegation_tier": "standard_balanced"},
            allowed_model_statuses=("active",),
        )
        self.assertEqual(active_decision["selected_model_id"], "synthetic_future_onboarded_slot")
        self.assertEqual(active_decision["selected_delegation_tier"], "standard_balanced")

        # 2. When routine_local slots are unavailable, fallback discovers
        # synthetic_future_onboarded_slot.
        routine_offline = {
            "snapshot_at_utc": "2026-12-13T12:00:00Z",
            "scope": "workspace",
            "remaining_budget_usd": 20.0,
            "period_budget_usd": 50.0,
            "models": [
                {"model_id": m["model_id"], "health_status": "unavailable"}
                for m in models
                if m["delegation_tier"] in {"routine_local", "standard_balanced"}
            ],
        }
        fallback_decision = select_route(
            models=augmented_models,
            router=det_router,
            goal={"complexity": "minimal", "delegation_tier": "routine_local"},
            usage_snapshot=routine_offline,
            allowed_model_statuses=("active", "planned"),
        )
        self.assertEqual(
            fallback_decision["selected_model_id"],
            "synthetic_future_onboarded_slot",
        )
        self.assertIn(
            "synthetic_future_onboarded_slot",
            fallback_decision["fallback_chain_candidates"],
        )

        # 3. With synthetic model active alongside another active slot and empty fallback_chain,
        # dynamic tier discovery still populates multi-slot fallback_chain_candidates.
        second_new = {
            **synthetic_new,
            "model_id": "synthetic_future_backup_slot",
            "delegation_tier": "complex_reasoning",
            "fallback_chain": [],
        }
        multi_active = select_route(
            models=[*planned_existing, synthetic_new, second_new],
            router=det_router,
            goal={"complexity": "standard", "delegation_tier": "standard_balanced"},
            allowed_model_statuses=("active",),
        )
        self.assertEqual(multi_active["selected_model_id"], "synthetic_future_onboarded_slot")
        self.assertIn("synthetic_future_backup_slot", multi_active["fallback_chain_candidates"])


class TestDrafterCheckerGateLoop(unittest.TestCase):
    """Verify unified Drafter-Checker-Gate loop, rollups, redaction, and CLI overrides."""

    def test_dynamic_slot_resolution_discovers_distinct_drafter_and_checker(self) -> None:
        """Omitting slot IDs resolves distinct drafter and checker slots strictly from catalogs."""
        models_catalog = _load_json("catalogs/models.json")
        routers_catalog = _load_json("catalogs/routers.json")
        caps_catalog = _load_json("catalogs/model_capabilities.json")

        drafter_id, checker_id, routing = resolve_drafter_and_checker_slots(
            drafter_slot_id=None,
            checker_slot_id=None,
            models_catalog=models_catalog,
            routers_catalog=routers_catalog,
            model_capabilities=caps_catalog,
            goal={"complexity": "minimal", "delegation_tier": "routine_local"},
        )
        self.assertTrue(drafter_id)
        self.assertTrue(checker_id)
        self.assertNotEqual(drafter_id, checker_id)
        self.assertEqual(routing["drafter"]["selection_mode"], "catalog_routed")
        self.assertEqual(routing["checker"]["selection_mode"], "catalog_routed")

    def test_gate_loop_agreement_disagreement_cost_latency_and_trajectory(self) -> None:
        """Unified gate loop emits agreed/disagreement rollups, valid trajectory, and redaction."""
        before_hashes = _catalog_sha256_snapshot()
        models_catalog = _load_json("catalogs/models.json")
        routers_catalog = _load_json("catalogs/routers.json")
        secrets_catalog = _load_json("catalogs/secrets.json")
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)

        # Synthetic catalog with realistic non-zero rates so cost rollup is verified cleanly.
        slot_a = {
            **models_catalog["models"][0],
            "model_id": "synthetic_local_drafter",
            "cost_per_1m_input": 0.0,
            "cost_per_1m_output": 0.0,
            "secret_ref": None,
            "endpoint_url": "http://localhost:11434/v1",
            "upstream_model": "local-draft-v1",
            "status": "active",
        }
        slot_b = {
            **models_catalog["models"][-1],
            "model_id": "synthetic_cloud_checker",
            "cost_per_1m_input": 2.0,
            "cost_per_1m_output": 6.0,
            "secret_ref": "secret://local_env/workspace/checker_token",
            "endpoint_url": "https://checker.example.internal/v1",
            "upstream_model": "cloud-check-v1",
            "status": "active",
        }
        custom_models = {"models": [slot_a, slot_b]}
        custom_caps = {
            "model_capabilities": [
                {
                    "model_id": "synthetic_local_drafter",
                    "runtime_class": "local_ollama",
                    "provider_family": "local_test",
                    "workflow_roles": ["drafter"],
                    "strengths": ["structured_json"],
                    "speed_tier": "fast",
                    "cost_profile": "zero_local",
                    "schema_maturity": "provisional",
                },
                {
                    "model_id": "synthetic_cloud_checker",
                    "runtime_class": "cloud_openai_compatible",
                    "provider_family": "cloud_test",
                    "workflow_roles": ["mismatch_checker"],
                    "strengths": ["mismatch_detection"],
                    "speed_tier": "fast",
                    "cost_profile": "standard_cloud",
                    "schema_maturity": "provisional",
                },
            ]
        }

        secret_token = "".join(["sk-proj-", "A" * 28])
        registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            env_resolver=EnvSecretResolver(
                env_getter={"MPROVENAI_SECRET_WORKSPACE_CHECKER_TOKEN": secret_token}.get
            ),
        )

        checker_reply_box = ["Checked cleanly: zero factual mismatches detected."]
        captured_trajectories: list[dict[str, Any]] = []

        def fake_transport(
            url: str,
            _headers: Mapping[str, str],
            _body: bytes,
            _timeout: int,
        ) -> HttpTransportResponse:
            if "localhost:11434" in url:
                decision = build_step_decision(
                    phase_delta="VERIFIED",
                    handoff_summary="Outcome: local drafter produced a clean step decision.",
                )
                return _make_chat_response(
                    json.dumps(decision),
                    prompt_tokens=100,
                    completion_tokens=40,
                    latency_ms=18,
                )
            return _make_chat_response(
                checker_reply_box[0],
                prompt_tokens=150,
                completion_tokens=50,
                latency_ms=32,
            )

        with (
            patch.dict("os.environ", {"MPROVENAI_LOCAL_MODEL": "", "MPROVENAI_LOCAL_ENDPOINT": ""}),
            tempfile.TemporaryDirectory() as tmp_dir,
        ):
            report_path = Path(tmp_dir) / "gate_loop_agreed.json"

            # 1. Agreed run with dynamic slot discovery + step_decision schema validation.
            agreed = run_drafter_checker_gate_loop(
                "Draft one valid step decision.",
                "Input state: phase=INIT.",
                models_catalog=custom_models,
                routers_catalog=routers_catalog,
                secrets_catalog=secrets_catalog,
                model_capabilities=custom_caps,
                secret_resolver=registry,
                expect_step_decision=True,
                telemetry_callback=captured_trajectories.append,
                output_path=report_path,
                http_transport=fake_transport,
            )
            self.assertEqual(agreed["status"], "ok", agreed)
            self.assertEqual(agreed["agreement_status"], "agreed")
            self.assertTrue(agreed["gates"]["passed"])
            self.assertEqual(agreed["gates"]["hit_count"], 0)
            self.assertEqual(agreed["input_tokens"], 250)
            self.assertEqual(agreed["output_tokens"], 90)
            self.assertEqual(agreed["metrics"]["total_tokens"], 340)
            self.assertEqual(agreed["total_latency_ms"], 50)
            self.assertAlmostEqual(agreed["estimated_cost_usd"], 0.0006, places=6)
            self.assertEqual(agreed["routing"]["drafter"]["model_id"], "synthetic_local_drafter")
            self.assertEqual(agreed["routing"]["checker"]["model_id"], "synthetic_cloud_checker")
            self.assertEqual(validate_payload(agreed["rl_trajectory_record"], traj_schema), [])
            self.assertEqual(verify_telemetry_redaction(agreed["rl_trajectory_record"]), [])
            self.assertEqual(
                agreed["rl_trajectory_record"]["checker_evaluation"]["agreement_status"],
                "agreed",
            )
            self.assertEqual(len(captured_trajectories), 1)
            self.assertTrue(report_path.is_file())
            self.assertNotIn(secret_token, report_path.read_text(encoding="utf-8"))

            # 2. Disagreement flagged (structured checker JSON with mismatches list).
            checker_reply_box[0] = json.dumps(
                {
                    "agreed": False,
                    "mismatches": [f"Phase mismatch near leaked ref {secret_token}"],
                }
            )
            flagged = run_drafter_checker_gate_loop(
                "Draft one valid step decision.",
                "Input state: phase=INIT.",
                drafter_slot_id="synthetic_local_drafter",
                checker_slot_id="synthetic_cloud_checker",
                models_catalog=custom_models,
                routers_catalog=routers_catalog,
                secrets_catalog=secrets_catalog,
                model_capabilities=custom_caps,
                secret_resolver=registry,
                expect_step_decision=True,
                http_transport=fake_transport,
            )
            self.assertEqual(flagged["status"], "ok")
            self.assertEqual(flagged["agreement_status"], "disagreement_flagged")
            self.assertTrue(flagged["gates"]["passed"])
            self.assertLess(
                flagged["rl_trajectory_record"]["reward_signal"],
                agreed["rl_trajectory_record"]["reward_signal"],
            )
            self.assertEqual(validate_payload(flagged["rl_trajectory_record"], traj_schema), [])
            self.assertNotIn(secret_token, json.dumps(flagged))
            self.assertIn(REDACTED_SECRET_PLACEHOLDER, json.dumps(flagged))
            self.assertEqual(scan_text_for_secrets(json.dumps(flagged)), [])

        self.assertEqual(_catalog_sha256_snapshot(), before_hashes)

    def test_gate_loop_blocks_invalid_output_framing_and_missing_secret(self) -> None:
        """Deterministic gates block negative framing, invalid schema, and missing secrets."""
        models_catalog = _load_json("catalogs/models.json")
        routers_catalog = _load_json("catalogs/routers.json")
        secrets_catalog = _load_json("catalogs/secrets.json")
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)

        empty_registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            env_resolver=EnvSecretResolver(env_getter=lambda _k: None),
        )

        # 1. Negative framing in draft blocks deterministically.
        def negative_draft_transport(
            _url: str, _h: Mapping[str, str], _b: bytes, _t: int
        ) -> HttpTransportResponse:
            return _make_chat_response("Do not proceed and never commit this draft.")

        neg_report = run_drafter_checker_gate_loop(
            "Summarize progress.",
            drafter_slot_id="local_ollama_qwen3_8_27b",
            checker_slot_id="local_ollama_qwen3_32b",
            models_catalog=models_catalog,
            routers_catalog=routers_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=empty_registry,
            http_transport=negative_draft_transport,
        )
        self.assertEqual(neg_report["status"], "blocked")
        self.assertEqual(neg_report["agreement_status"], "blocked")
        self.assertFalse(neg_report["gates"]["passed"])
        self.assertIn("negative_framing", neg_report["gates"]["failure_ids"])
        self.assertEqual(neg_report["rl_trajectory_record"]["status"], "blocked")
        self.assertEqual(validate_payload(neg_report["rl_trajectory_record"], traj_schema), [])

        # 2. Invalid step_decision JSON blocks deterministically when expect_step_decision=True.
        def bad_schema_transport(
            _url: str, _h: Mapping[str, str], _b: bytes, _t: int
        ) -> HttpTransportResponse:
            return _make_chat_response(json.dumps({"unexpected_key": True}))

        schema_report = run_drafter_checker_gate_loop(
            "Return step_decision JSON.",
            drafter_slot_id="local_ollama_qwen3_8_27b",
            checker_slot_id="local_ollama_qwen3_32b",
            models_catalog=models_catalog,
            routers_catalog=routers_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=empty_registry,
            expect_step_decision=True,
            http_transport=bad_schema_transport,
        )
        self.assertEqual(schema_report["status"], "blocked")
        self.assertEqual(schema_report["agreement_status"], "blocked")
        self.assertFalse(schema_report["gates"]["passed"])
        self.assertEqual(validate_payload(schema_report["rl_trajectory_record"], traj_schema), [])

        # 3. Missing external secret on checker slot blocks cleanly with zero crash.
        missing_secret_report = run_drafter_checker_gate_loop(
            "Summarize cleanly.",
            drafter_slot_id="local_ollama_qwen3_8_27b",
            checker_slot_id="cloud_groq_openai_gpt_oss_120b",
            models_catalog=models_catalog,
            routers_catalog=routers_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=empty_registry,
            http_transport=lambda _u, _h, _b, _t: _make_chat_response("Clean affirmative draft."),
        )
        self.assertEqual(missing_secret_report["status"], "blocked")
        self.assertEqual(missing_secret_report["agreement_status"], "blocked")
        self.assertEqual(
            validate_payload(missing_secret_report["rl_trajectory_record"], traj_schema), []
        )

    def test_cli_checker_overrides_and_gate_loop_flags(self) -> None:
        """CLI forwards --checker-* flags into checker_overrides and invokes --gate-loop."""
        captured_pair: dict[str, Any] = {}
        captured_gate: dict[str, Any] = {}

        def fake_pair(*args: Any, **kwargs: Any) -> dict[str, Any]:
            captured_pair["args"] = args
            captured_pair["kwargs"] = kwargs
            return {"status": "ok", "catalogs_mutated": False}

        def fake_gate(*args: Any, **kwargs: Any) -> dict[str, Any]:
            captured_gate["args"] = args
            captured_gate["kwargs"] = kwargs
            return {
                "status": "ok",
                "agreement_status": "agreed",
                "catalogs_mutated": False,
            }

        buf = io.StringIO()
        with (
            patch("adapters.model_check.run_drafter_and_checker", side_effect=fake_pair),
            redirect_stdout(buf),
        ):
            rc = model_check_cli_main(
                [
                    "--slot",
                    "local_ollama_qwen3_8_27b",
                    "--checker-slot",
                    "cloud_groq_openai_gpt_oss_120b",
                    "--prompt",
                    "Draft cleanly.",
                    "--checker-endpoint",
                    "https://override-checker.example.internal/v1",
                    "--checker-upstream-model",
                    "override-checker-model",
                    "--checker-secret-ref",
                    "secret://local_env/workspace/custom_checker_key",
                    "--checker-user-agent",
                    "CustomCheckerUA/1.0",
                    "--checker-header",
                    "X-Checker-Trace=ok",
                ]
            )
        self.assertEqual(rc, 0)
        c_ovr = captured_pair["kwargs"]["checker_overrides"]
        self.assertEqual(c_ovr["endpoint_url"], "https://override-checker.example.internal/v1")
        self.assertEqual(c_ovr["upstream_model"], "override-checker-model")
        self.assertEqual(c_ovr["secret_ref"], "secret://local_env/workspace/custom_checker_key")
        self.assertEqual(c_ovr["user_agent"], "CustomCheckerUA/1.0")
        self.assertEqual(c_ovr["extra_headers"], {"X-Checker-Trace": "ok"})

        buf_gate = io.StringIO()
        with (
            patch("adapters.model_check.run_drafter_checker_gate_loop", side_effect=fake_gate),
            redirect_stdout(buf_gate),
        ):
            rc_gate = model_check_cli_main(
                [
                    "--gate-loop",
                    "--delegation-tier",
                    "routine_local",
                    "--prompt",
                    "Verify dynamic gate loop.",
                    "--checker-endpoint",
                    "https://gate-checker.example.internal/v1",
                    "--checker-upstream-model",
                    "gate-checker-v1",
                    "--checker-secret-ref",
                    "secret://local_env/workspace/gate_key",
                    "--checker-user-agent",
                    "GateLoopUA/1.0",
                ]
            )
        self.assertEqual(rc_gate, 0)
        self.assertIsNone(captured_gate["kwargs"]["drafter_slot_id"])
        self.assertIsNone(captured_gate["kwargs"]["checker_slot_id"])
        self.assertEqual(captured_gate["kwargs"]["goal"]["delegation_tier"], "routine_local")
        gate_c_ovr = captured_gate["kwargs"]["checker_overrides"]
        self.assertEqual(gate_c_ovr["endpoint_url"], "https://gate-checker.example.internal/v1")
        self.assertEqual(gate_c_ovr["upstream_model"], "gate-checker-v1")
        self.assertEqual(gate_c_ovr["secret_ref"], "secret://local_env/workspace/gate_key")
        self.assertEqual(gate_c_ovr["user_agent"], "GateLoopUA/1.0")

    def test_gate_loop_edge_cases_and_resolution_fallbacks(self) -> None:
        """Cover natural-text disagreement, JSON flags, custom gates, and fallback resolution."""
        models_catalog = _load_json("catalogs/models.json")
        secrets_catalog = _load_json("catalogs/secrets.json")
        caps_catalog = _load_json("catalogs/model_capabilities.json")
        empty_registry = build_default_secret_resolver_registry(
            secrets_catalog=secrets_catalog,
            env_resolver=EnvSecretResolver(env_getter=lambda _k: None),
        )

        # 1. Capability fallback when routers_catalog is omitted and error on empty models.
        d_id, c_id, meta = resolve_drafter_and_checker_slots(
            drafter_slot_id=None,
            checker_slot_id=None,
            models_catalog=models_catalog,
            routers_catalog=None,
            model_capabilities=caps_catalog,
            prefer_distinct_checker=False,
        )
        self.assertTrue(d_id)
        self.assertTrue(c_id)
        self.assertEqual(meta["drafter"]["selection_mode"], "capability_fallback")
        with self.assertRaises(ValueError):
            resolve_drafter_and_checker_slots(
                drafter_slot_id=None,
                checker_slot_id=None,
                models_catalog={"models": []},
            )

        # 2. Natural-language mismatch detection flags disagreement cleanly.
        responses = iter(
            [
                _make_chat_response("Affirmative draft summary."),
                _make_chat_response("Mismatch detected: draft omitted the required milestone id."),
            ]
        )
        nl_flag = run_drafter_checker_gate_loop(
            "Summarize cleanly.",
            drafter_slot_id="local_ollama_qwen3_8_27b",
            checker_slot_id="local_ollama_qwen3_32b",
            allow_same_family=True,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=empty_registry,
            http_transport=lambda _u, _h, _b, _t: next(responses),
        )
        self.assertEqual(nl_flag["agreement_status"], "disagreement_flagged")

        # 3. Structured JSON verdict="aligned" confirms agreement; custom gate blocks cleanly.
        aligned_resps = iter(
            [
                _make_chat_response("Clean affirmative draft."),
                _make_chat_response(json.dumps({"verdict": "aligned", "mismatch_detected": False})),
            ]
        )
        custom_blocked = run_drafter_checker_gate_loop(
            "Summarize cleanly.",
            drafter_slot_id="local_ollama_qwen3_8_27b",
            checker_slot_id="local_ollama_qwen3_32b",
            allow_same_family=True,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=empty_registry,
            extra_gate_checker=lambda _ctx: ["custom deterministic invariant hit"],
            http_transport=lambda _u, _h, _b, _t: next(aligned_resps),
        )
        self.assertEqual(custom_blocked["status"], "blocked")
        self.assertEqual(custom_blocked["agreement_status"], "blocked")
        self.assertEqual(custom_blocked["gates"]["hit_count"], 1)

        # 4. Stateful drift + conversation history markers block deterministically.
        drift_resps = iter(
            [
                _make_chat_response("I remember from previous turns in conversation history."),
                _make_chat_response("Confirmed cleanly."),
            ]
        )
        drift_blocked = run_drafter_checker_gate_loop(
            "Summarize cleanly.",
            drafter_slot_id="local_ollama_qwen3_8_27b",
            checker_slot_id="local_ollama_qwen3_32b",
            allow_same_family=True,
            models_catalog=models_catalog,
            secrets_catalog=secrets_catalog,
            secret_resolver=empty_registry,
            http_transport=lambda _u, _h, _b, _t: next(drift_resps),
        )
        self.assertEqual(drift_blocked["status"], "blocked")
        self.assertIn("drift", drift_blocked["gates"]["failure_ids"])
        self.assertIn("raw_conversation_history", drift_blocked["gates"]["failure_ids"])

    def test_boundaries_complexity_security_and_anti_hardcoding(self) -> None:
        """New adapter modules satisfy purity, complexity <= 10, security, and zero hardcoding."""
        py_files = sorted([*Path("src/mprovenAI").rglob("*.py"), *Path("adapters").rglob("*.py")])
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check(py_files, max_complexity=10), [])
        self.assertEqual(module_size_cap_check(py_files, base_dir=Path(".")), [])
        self.assertEqual(static_security_scan(py_files), [])

        checked_modules = [
            Path("adapters/model_check.py"),
            Path("adapters/model_check_parts/slot_resolution.py"),
            Path("adapters/model_check_parts/evaluation.py"),
            Path("adapters/model_check_parts/gate_loop.py"),
            Path("adapters/model_check_parts/cli.py"),
            Path("adapters/model_check_parts/prompt_assembly.py"),
        ]
        forbidden_tokens = (
            "local_ollama_qwen3_8_27b",
            "cloud_groq_openai_gpt_oss_120b",
            "cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b",
            "llama-3.3-70b-versatile",
            "nemotron",
            "api.groq.com",
            "integrate.api.nvidia.com",
            "localhost:11434",
        )
        for mod_path in checked_modules:
            text = mod_path.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                self.assertNotIn(token, text, f"hardcoded token {token!r} in {mod_path}")

    @unittest.skipUnless(
        os.environ.get("MPROVENAI_RUN_LIVE_SMOKE") == "1",
        "Opt-in live smoke test; set MPROVENAI_RUN_LIVE_SMOKE=1 to exercise live endpoints.",
    )
    def test_opt_in_live_drafter_checker_gate_loop_smoke(self) -> None:
        """Opt-in live smoke test running Drafter-Checker-Gate loop across configured slots."""
        drafter_slot = os.environ.get("MPROVENAI_LIVE_DRAFTER_SLOT", "").strip() or None
        checker_slot = os.environ.get("MPROVENAI_LIVE_CHECKER_SLOT", "").strip() or None
        report = run_drafter_checker_gate_loop(
            "Summarize the input cleanly in two affirmative sentences.",
            "mprovenAI runs deterministic zero-token gates ahead of model commits.",
            drafter_slot_id=drafter_slot,
            checker_slot_id=checker_slot,
            probe_first=True,
        )
        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        self.assertEqual(validate_payload(report["rl_trajectory_record"], traj_schema), [])
        self.assertEqual(verify_telemetry_redaction(report["rl_trajectory_record"]), [])
        self.assertEqual(scan_text_for_secrets(json.dumps(report)), [])
        self.assertIn(report["agreement_status"], {"agreed", "disagreement_flagged"})


if __name__ == "__main__":
    unittest.main()
