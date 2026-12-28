"""Synthetic tests for auto-probe secret handoff, reactive failover, setup menu, and archive."""

from __future__ import annotations

import json
import unittest
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters import (
    BitwardenCommandResult,
    BitwardenSecretResolver,
    EnvSecretResolver,
    HttpTransportResponse,
    OsKeyringSecretResolver,
    SecretResolverRegistry,
    run_drafter_checker_gate_loop,
    run_guided_setup,
)
from adapters.model_check_parts.loop_fallback import is_recoverable_slot_failure, mark_slot_degraded

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import (
    complexity_cap_check,
    module_boundary_check,
    static_security_scan,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import RL_TRAJECTORY_SCHEMA_PATH, scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload


def _synthetic_catalog_and_caps() -> tuple[dict[str, Any], dict[str, Any]]:
    """Build synthetic models + capabilities with three ready cloud slots and one template slot."""
    base: dict[str, Any] = {
        "provider": "synthetic_cloud",
        "adapter_type": "openai_compatible",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "fallback_chain": [],
        "context_window": 128000,
        "max_input_tokens": 119808,
        "max_output_tokens": 8192,
        "context_tier": "large",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 900,
        "tier": "fast",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 60,
        "tpm_limit": 250000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 60,
        "capabilities": ["code_generation", "json_schema_strict", "compact_handoff"],
        "quota_policy": {"daily_token_limit": 2000000, "monthly_budget_usd": 25.0},
        "allowed_harness_types": ["dev", "prod", "review"],
        "status": "planned",
    }
    specs = (
        ("synth_cloud_alpha", "https://alpha.example/v1", "alpha_key", "routine_local", 0.72),
        ("synth_cloud_beta", "https://beta.example/v1", "beta_key", "standard_balanced", 0.64),
        ("synth_cloud_gamma", "https://gamma.example/v1", "gamma_key", "standard_balanced", 0.58),
        ("synth_cloud_template_only", None, "template_key", "standard_balanced", 0.50),
    )
    models = [
        {
            **base,
            "model_id": mid,
            "provider": f"synthetic_cloud_{mid.rsplit('_', 1)[-1]}",
            "endpoint_url": ep,
            "upstream_model": f"{mid}-upstream",
            "secret_ref": f"secret://local_env/workspace/{key_name}",
            "delegation_tier": tier,
            "rl_prior_weight": prior,
            "description": f"Synthetic cloud slot {mid}.",
        }
        for mid, ep, key_name, tier, prior in specs
    ]
    caps = {
        "model_capabilities": [
            {
                "model_id": m["model_id"],
                "runtime_class": "cloud_openai_compatible",
                "provider_family": "synthetic_cloud",
                "workflow_roles": ["drafter", "mismatch_checker"],
                "strengths": ["low_latency"],
                "speed_tier": "fast",
                "cost_profile": "standard_cloud",
            }
            for m in models
        ]
    }
    return {"models": models}, caps


def _offline_probe(_url: str, _headers: Mapping[str, str], _timeout: int) -> HttpTransportResponse:
    raise OSError("local runtime offline")


def _chat_ok(text: str, latency_ms: int = 20) -> HttpTransportResponse:
    body = json.dumps(
        {
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 14, "completion_tokens": 8},
        }
    )
    return HttpTransportResponse(status_code=200, body=body, headers={}, latency_ms=latency_ms)


def _bitwarden_registry(
    secrets_catalog: Mapping[str, Any],
    bw_items: Mapping[str, str],
    *,
    kr_store: Mapping[tuple[str, str], str] | None = None,
) -> SecretResolverRegistry:
    """Build a multi-backend registry with synthetic Bitwarden items and optional OS keyring."""

    def bw_runner(args: Sequence[str]) -> BitwardenCommandResult:
        if args[0] == "status":
            return BitwardenCommandResult(0, '{"status":"unlocked"}', "")
        item = next((arg for arg in args[1:] if arg in bw_items), "")
        if item in bw_items:
            return BitwardenCommandResult(
                0, json.dumps({"login": {"password": bw_items[item]}}), ""
            )
        return BitwardenCommandResult(1, "", "Not found.")

    bw_res = BitwardenSecretResolver(
        command_runner=bw_runner,
        session_getter=lambda k: "active-session" if k == "BW_SESSION" else None,
    )
    kr_map = dict(kr_store or {})
    return SecretResolverRegistry(
        [
            bw_res,
            OsKeyringSecretResolver(keyring_getter=lambda svc, acct: kr_map.get((svc, acct))),
            EnvSecretResolver(env_getter=lambda _k: None),
        ],
        secrets_catalog=secrets_catalog,
    )


class AutoProbeHandoffAndFailoverTests(unittest.TestCase):
    """Verify secret-backend auto-handoff, reactive failover, setup menu, and roadmap archival."""

    def setUp(self) -> None:
        self.secrets_catalog, s_err = load_catalog_payload(Path("catalogs/secrets.json"))
        self.routers_catalog, r_err = load_catalog_payload(Path("catalogs/routers.json"))
        self.onboarding_profiles, p_err = load_catalog_payload(
            Path("catalogs/onboarding_profiles.json")
        )
        self.assertIsNone(s_err)
        self.assertIsNone(r_err)
        self.assertIsNone(p_err)
        assert isinstance(self.secrets_catalog, Mapping)
        assert isinstance(self.routers_catalog, Mapping)
        assert isinstance(self.onboarding_profiles, Mapping)
        self.usage_schema = load_schema(Path("catalogs/schemas/usage_snapshot.json"))
        self.traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        self.models_cat, self.caps = _synthetic_catalog_and_caps()

    def _run_auto_loop(
        self, registry: SecretResolverRegistry, http_transport: Any, **extra: Any
    ) -> dict[str, Any]:
        return run_drafter_checker_gate_loop(
            "Summarize auto-probe handoff and failover affirmatively.",
            "Catalog-driven routing resolves healthy slots cleanly.",
            goal={"complexity": "standard", "delegation_tier": "routine_local"},
            models_catalog=self.models_cat,
            routers_catalog=self.routers_catalog,
            secrets_catalog=self.secrets_catalog,
            model_capabilities=self.caps,
            onboarding_profiles=self.onboarding_profiles,
            secret_resolver=registry,
            auto_probe=True,
            probe_transport=_offline_probe,
            http_transport=http_transport,
            **extra,
        )

    def test_auto_probe_hands_off_discovered_secret_backend_without_flag(self) -> None:
        """Auto-probe hands off bitwarden automatically and still honors explicit overrides."""
        assert isinstance(self.secrets_catalog, Mapping)
        alpha_secret = "sk-bw-alpha-secret-1111222233334444"
        beta_secret = "sk-bw-beta-secret-5555666677778888"
        custom_secret = "sk-kr-custom-override-999900001111"
        registry = _bitwarden_registry(
            self.secrets_catalog,
            {
                "mprovenAI/workspace/alpha_key": alpha_secret,
                "mprovenAI/workspace/beta_key": beta_secret,
            },
            kr_store={("mprovenAI:workspace", "custom_alpha_key"): custom_secret},
        )
        seen_auth: list[str] = []

        def transport(
            url: str, headers: Mapping[str, str], _body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            seen_auth.append(headers.get("Authorization", ""))
            return _chat_ok("Auto-handoff ok." if "alpha." in url else "Verified zero mismatches.")

        report = self._run_auto_loop(registry, transport)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["drafter"]["model_id"], "synth_cloud_alpha")
        self.assertEqual(report["mismatch_checker"]["model_id"], "synth_cloud_beta")
        self.assertEqual(seen_auth, [f"Bearer {alpha_secret}", f"Bearer {beta_secret}"])
        self.assertEqual(
            report["routing"]["resolved_secret_backends"],
            {"synth_cloud_alpha": "bitwarden", "synth_cloud_beta": "bitwarden"},
        )
        serialized = json.dumps(report)
        self.assertNotIn(alpha_secret, serialized)
        self.assertNotIn(beta_secret, serialized)
        self.assertEqual(scan_payload_sensitive_data(report, check_pii=True), [])

        seen_override: list[str] = []

        def override_transport(
            url: str, headers: Mapping[str, str], _body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            seen_override.append(headers.get("Authorization", ""))
            return _chat_ok("Override ok." if "alpha." in url else "Verified zero mismatches.")

        ovr_report = self._run_auto_loop(
            registry,
            override_transport,
            drafter_overrides={"secret_ref": "secret://os_keyring/workspace/custom_alpha_key"},
        )
        self.assertEqual(ovr_report["status"], "ok")
        self.assertEqual(seen_override, [f"Bearer {custom_secret}", f"Bearer {beta_secret}"])
        self.assertNotIn(custom_secret, json.dumps(ovr_report))

    def test_reactive_failover_on_404_degrades_slot_and_tracks_attempted_models(self) -> None:
        """HTTP 404 marks failing slot degraded and fails over across 2-slot and 3-slot pools."""
        assert isinstance(self.secrets_catalog, Mapping)
        bw_two = {
            "mprovenAI/workspace/alpha_key": "sk-bw-failover-alpha-111122223333",
            "mprovenAI/workspace/beta_key": "sk-bw-failover-beta-444455556666",
        }
        beta_calls = 0

        def transport_404(
            url: str, _headers: Mapping[str, str], _body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            nonlocal beta_calls
            if "alpha." in url:
                return HttpTransportResponse(404, '{"error":"model deprecated"}', {}, 15)
            beta_calls += 1
            return _chat_ok(
                "Failover draft ok." if beta_calls == 1 else "Verified zero mismatches."
            )

        report = self._run_auto_loop(
            _bitwarden_registry(self.secrets_catalog, bw_two),
            transport_404,
            allow_same_family=True,
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["agreement_status"], "agreed")
        self.assertTrue(report["routing"]["failover_occurred"])
        self.assertEqual(report["drafter"]["model_id"], "synth_cloud_beta")
        self.assertEqual(report["mismatch_checker"]["model_id"], "synth_cloud_beta")
        expected_two = ["synth_cloud_alpha", "synth_cloud_beta"]
        self.assertEqual(report["metrics"]["attempted_models"], expected_two)
        self.assertEqual(report["rl_trajectory_record"]["attempted_models"], expected_two)
        self.assertEqual(validate_payload(report["usage_snapshot"], self.usage_schema), [])
        self.assertEqual(validate_payload(report["rl_trajectory_record"], self.traj_schema), [])
        snap_health = {
            m["model_id"]: m["health_status"] for m in report["usage_snapshot"]["models"]
        }
        self.assertEqual(snap_health["synth_cloud_alpha"], "degraded")
        self.assertEqual(snap_health["synth_cloud_beta"], "healthy")

        bw_three = {**bw_two, "mprovenAI/workspace/gamma_key": "sk-bw-failover-gamma-777788889999"}

        def transport_three(
            url: str, _headers: Mapping[str, str], _body: bytes, _timeout: int
        ) -> HttpTransportResponse:
            if "alpha." in url:
                return HttpTransportResponse(404, '{"error":"gone"}', {}, 10)
            if "beta." in url:
                return _chat_ok("Beta drafted cleanly after alpha 404.")
            return _chat_ok("Gamma checked cleanly with zero mismatches.")

        distinct = self._run_auto_loop(
            _bitwarden_registry(self.secrets_catalog, bw_three), transport_three
        )
        self.assertEqual(distinct["status"], "ok")
        self.assertEqual(distinct["drafter"]["model_id"], "synth_cloud_beta")
        self.assertEqual(distinct["mismatch_checker"]["model_id"], "synth_cloud_gamma")
        self.assertEqual(
            distinct["metrics"]["attempted_models"],
            ["synth_cloud_alpha", "synth_cloud_beta", "synth_cloud_gamma"],
        )

        self.assertTrue(
            is_recoverable_slot_failure({"status": "error", "error": {"status_code": 429}})
        )
        self.assertTrue(
            is_recoverable_slot_failure(
                {
                    "status": "error",
                    "error": {"status_code": None, "failure_id": "model_unavailable"},
                }
            )
        )
        self.assertFalse(
            is_recoverable_slot_failure(
                {
                    "status": "error",
                    "error": {"status_code": 401, "failure_id": "model_unavailable"},
                }
            )
        )
        orig_snap = {"models": [{"model_id": "slot_x", "health_status": "healthy"}]}
        degraded = mark_slot_degraded(orig_snap, "slot_x")
        assert degraded is not None
        self.assertEqual(orig_snap["models"][0]["health_status"], "healthy")
        self.assertEqual(degraded["models"][0]["health_status"], "degraded")

    def test_setup_hides_template_only_slots_and_uses_neutral_ranking_labels(self) -> None:
        """Guided --setup hides template-only slots by default and emits neutral ranking labels."""
        assert isinstance(self.secrets_catalog, Mapping)
        registry = _bitwarden_registry(self.secrets_catalog, {})
        for label, show_templates in (("default", False), ("all", True)):
            lines: list[str] = []
            answers = iter(["1", "skip"])

            def _next_answer(_p: str, it: Iterator[str] = answers) -> str:
                return next(it)

            run_guided_setup(
                self.models_cat,
                secrets_catalog=self.secrets_catalog,
                onboarding_profiles=self.onboarding_profiles,
                input_fn=_next_answer,
                probe_transport=_offline_probe,
                secret_resolver=registry,
                output_fn=lines.append,
                include_unconfigured_templates=show_templates,
            )
            menu_text = "\n".join(lines)
            if label == "default":
                self.assertIn("synth_cloud_alpha", menu_text)
                self.assertNotIn("synth_cloud_template_only", menu_text)
                self.assertIn("top-ranked", menu_text)
                self.assertNotIn(", default", menu_text)
                self.assertEqual(negative_framing_detector(menu_text), [])
                self.assertEqual(stateful_drift_detector(menu_text), [])
            else:
                self.assertIn("synth_cloud_template_only", menu_text)

    def test_roadmap_archival_and_module_invariants(self) -> None:
        """Verify roadmap archival schema compliance, UI enrichment, line caps, and boundaries."""
        roadmap, rm_err = load_catalog_payload(Path("catalogs/roadmap.json"))
        completed, comp_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(rm_err)
        self.assertIsNone(comp_err)
        assert isinstance(roadmap, Mapping) and isinstance(completed, Mapping)
        rm_schema = load_schema(Path("catalogs/schemas/roadmap.json"))
        comp_schema = load_schema(Path("catalogs/schemas/roadmap_completed.json"))
        self.assertEqual(validate_payload(dict(roadmap), rm_schema), [])
        self.assertEqual(validate_payload(dict(completed), comp_schema), [])

        open_by_id = {s["slice_id"]: s for s in roadmap["slices"]}
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertEqual(set(open_by_id).intersection(set(done_by_id)), set())
        self.assertNotIn("zero-prereq-onboarding-and-runtime-discovery", open_by_id)
        archived = done_by_id["zero-prereq-onboarding-and-runtime-discovery"]
        self.assertEqual(archived["status"], "completed")
        self.assertEqual(archived["pr_ref"], "#97")
        self.assertEqual(archived["merged_commit"], "ff6e9d2e4e00e733c3fdeaa5fdefd565c725560b")
        self.assertEqual(done_by_id["live-multimodel-drafter-checker-loop"]["status"], "completed")

        ui_slice = open_by_id["thin-local-ui-and-edge-bridge"]
        self.assertIn("plain-English provider setup", ui_slice["objective"])
        self.assertIn("Bitwarden", ui_slice["objective"])
        self.assertIn("template-only slots", ui_slice["objective"])

        adapter_paths = [
            Path("adapters/model_check_parts/loop_fallback.py"),
            Path("adapters/model_check_parts/gate_loop.py"),
            Path("adapters/onboarding_parts/setup_wizard.py"),
        ]
        for path in adapter_paths:
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 350, str(path))
        self.assertLessEqual(len(Path(__file__).read_text(encoding="utf-8").splitlines()), 400)
        self.assertEqual(module_boundary_check(), [])
        self.assertEqual(complexity_cap_check(adapter_paths, max_complexity=10), [])
        self.assertEqual(static_security_scan(adapter_paths), [])


if __name__ == "__main__":
    unittest.main()
