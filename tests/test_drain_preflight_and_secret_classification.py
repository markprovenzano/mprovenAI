"""Anti-mock regression proofs 3 & 4: drain pre-flight gate and secret_unavailable."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.contracts import EnvSecretResolver, SecretResolverRegistry, SecretValue
from adapters.eval_parts.metrics import extract_run_metric
from adapters.model_check_parts.runner import run_model_check
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.drain.modes import format_drain_plan, format_morning_brief_markdown
from adapters.quota_engine.drain.planner import build_drain_plan, run_drain_session
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.secret_parts.bitwarden import BitwardenCommandResult, BitwardenSecretResolver
from adapters.transport import GenericCatalogModelAdapter

_SYNTH_SECRET_A = "".join(["synth-part-a-", "7" * 16])
_SYNTH_SECRET_KEY = "".join(["synth-key-tok-", "8" * 16])


def _slot(slot_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": slot_id,
        "provider": "synth_cloud_a",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://synth-a.invalid/v1",
        "upstream_model": "synth-org/synth-beta-70b",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "secret_ref": "secret://bitwarden/workspace/synth_a_key",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 512,
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "latency_p95_ms": 800,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 30,
        "tpm_limit": 100000,
        "timeout_seconds": 30,
        "status": "active",
    }
    base.update(overrides)
    return base


def _local_slot(slot_id: str, upstream: str) -> dict[str, Any]:
    return _slot(
        slot_id,
        provider="local_gpu",
        adapter_type="ollama",
        endpoint_url="http://localhost:11434/v1",
        upstream_model=upstream,
        secret_ref=None,
        privacy_tier="local_only",
    )


def _synth_quota_catalog() -> dict[str, Any]:
    return {
        "schema_maturity": "provisional",
        "scarcity_policy": {
            "scarce_rpd_ceiling": 100,
            "utilization_ramp_hours_before_reset": 4.0,
            "interactive_reserve_ratio": 0.2,
            "default_upstream_burst_cooldown_seconds": 120,
        },
        "offline_drain_policy": {
            "default_wake_buffer_minutes": 15,
            "default_max_cost_usd": 0.0,
            "allow_post_reset_budget_by_default": False,
            "default_modes": ["calibrate", "work", "mixed"],
            "max_consecutive_infra_errors_per_model": 3,
        },
        "providers": [
            {
                "provider_id": "synth_cloud_a",
                "tier": "free",
                "limit_scope": "per_model",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [
                    {
                        "window_name": "rpd",
                        "metric": "requests",
                        "limit": 200,
                        "reset_policy": "calendar_midnight_tz",
                        "timezone": "UTC",
                    }
                ],
                "status": "active",
            },
            {
                "provider_id": "local_gpu",
                "tier": "local_unlimited",
                "limit_scope": "unlimited",
                "count_failed_requests_against_quota": False,
                "reset_timezone": "UTC",
                "account_windows": [],
                "model_default_windows": [],
                "status": "active",
            },
        ],
    }


class TestProof3DrainPreflightReadinessGate(unittest.TestCase):
    """Drain excludes unready cloud slots at pre-flight, avoids sleeping, and runs local."""

    def test_locked_vault_with_dummy_bw_session_skips_cloud_and_runs_local_without_sleep(
        self,
    ) -> None:
        now = datetime(2026, 12, 31, 22, 0, 0, tzinfo=UTC)
        cat = load_provider_quotas_catalog(payload=_synth_quota_catalog())
        store = RuntimeStateStore(db_path=":memory:")
        self.addCleanup(store.close)
        engine = UnifiedQuotaEngine(catalog=cat, store=store, clock=lambda: now)

        cloud_slot = _slot(
            "synth_cloud_locked",
            provider="synth_cloud_a",
            upstream_model="synth-org/synth-beta-70b",
            secret_ref="secret://bitwarden/workspace/synth_locked",
        )
        local_a = _local_slot("synth_local_a", "synth-alpha:8b")
        local_b = _local_slot("synth_local_b", "synth-gamma:14b")
        models = {"models": [cloud_slot, local_a, local_b]}
        secrets_cat = {
            "adapters": [
                {
                    "id": "bitwarden",
                    "status": "active",
                    "preference_rank": 1,
                    "allowed_environments": ["local"],
                },
                {
                    "id": "local_env",
                    "status": "active",
                    "preference_rank": 3,
                    "allowed_environments": ["local"],
                },
            ]
        }
        dummy_env = {"BW_SESSION": "dummy-nonempty-token"}.get
        locked_bw = BitwardenSecretResolver(
            command_runner=lambda _a: BitwardenCommandResult(
                0, json.dumps({"status": "locked"}), ""
            ),
            session_getter=dummy_env,
        )
        reg = SecretResolverRegistry([locked_bw, EnvSecretResolver(env_getter=lambda _k: None)])

        plan = build_drain_plan(
            engine,
            models,
            mode="calibrate",
            started_at_utc=now,
            ends_at_utc=now + timedelta(hours=4),
            secret_resolver=reg,
            secrets_catalog=secrets_cat,
            env_getter=dummy_env,
        )
        self.assertEqual(plan["expiring_first_wave"], [])
        self.assertEqual(plan["standard_cloud_wave"], [])
        self.assertEqual(
            [r["slot_id"] for r in plan["local_lanes"]], ["synth_local_a", "synth_local_b"]
        )
        skipped = plan.get("skipped_unauthenticated_slots") or []
        self.assertEqual([s["slot_id"] for s in skipped], ["synth_cloud_locked"])
        self.assertTrue(
            all(r["checker_slot_id"] != "synth_cloud_locked" for r in plan["local_lanes"])
        )

        sleeps: list[float] = []
        executed: list[str] = []

        def local_runner(item: Mapping[str, Any]) -> Mapping[str, Any]:
            executed.append(str(item["slot_id"]))
            return {"succeeded": True, "status_code": 200, "trials_recorded": 1}

        with tempfile.TemporaryDirectory() as tmp:
            summary = run_drain_session(
                engine,
                models,
                mode="calibrate",
                for_duration="4h",
                now=now,
                reports_dir=Path(tmp),
                job_runner=local_runner,
                sleeper=sleeps.append,
                max_iterations=2,
                secret_resolver=reg,
                secrets_catalog=secrets_cat,
                env_getter=dummy_env,
                warehouse_projector=lambda: {"rows_ingested": 2},
            )
            cli_text = format_drain_plan(summary)
            brief_text = format_morning_brief_markdown(summary)
            self.assertIn("Skipped (Credentials Unset / Vault Unauthenticated)", cli_text)
            self.assertIn("synth_cloud_locked", cli_text)
            self.assertIn("Skipped (Credentials Unset / Vault Unauthenticated)", brief_text)
            self.assertIn("synth_cloud_locked", brief_text)
            self.assertEqual(sleeps, [])
            self.assertEqual(len(executed), 2)
            self.assertTrue(all(s in {"synth_local_a", "synth_local_b"} for s in executed))


class TestProof4SecretUnavailableClassification(unittest.TestCase):
    """endpoint_secret_vars errors classify as secret_unavailable with zero secret leaks."""

    def test_endpoint_secret_var_errors_classify_as_secret_unavailable_and_scrub(self) -> None:
        slot = _slot(
            "synth_cf_template",
            endpoint_url="https://api.synth.invalid/accounts/{account_id}/zones/{zone_id}/v1",
            secret_ref="secret://local_env/workspace/synth_key",
            endpoint_secret_vars={
                "account_id": "secret://local_env/workspace/synth_acct",
                "zone_id": "secret://bitwarden/workspace/synth_missing_zone",
            },
        )

        class _PartialSecretResolver:
            adapter_id = "local_env"

            def supports_environment(self, _env: str) -> bool:
                return True

            def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
                del environment
                if "synth_acct" in secret_ref:
                    return SecretValue(_SYNTH_SECRET_A, ref=secret_ref)
                if "synth_key" in secret_ref:
                    return SecretValue(_SYNTH_SECRET_KEY, ref=secret_ref)
                raise KeyError(f"missing vault entry for {secret_ref} (acct={_SYNTH_SECRET_A})")

        resolver = _PartialSecretResolver()
        rep = run_model_check(
            "synth_cf_template",
            "Say ok",
            models_catalog={"models": [slot]},
            secret_resolver=resolver,  # type: ignore[arg-type]
            enable_fault_attribution=False,
        )
        self.assertEqual(rep["status"], "error")
        self.assertEqual(rep["error"]["failure_id"], "secret_unavailable")
        dumped = json.dumps(rep, default=str)
        self.assertNotIn(_SYNTH_SECRET_A, dumped)
        self.assertNotIn(_SYNTH_SECRET_KEY, dumped)

        adapter = GenericCatalogModelAdapter.for_catalog_models({"models": [slot]})
        probe = adapter.probe_endpoint_reachability(
            slot,
            secret_resolver=resolver,  # type: ignore[arg-type]
        )
        self.assertFalse(probe["reachable"])
        self.assertEqual(probe.get("failure_id"), "secret_unavailable")
        self.assertNotIn(_SYNTH_SECRET_A, json.dumps(probe, default=str))

        metric = extract_run_metric(
            {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth_cf_template",
                "display_slot_id": "synth_cf_template",
                "checker_slot_id": "synth_checker",
                "case": {"case_id": "c1", "step_name": "eval_c1"},
            },
            {
                "status": "blocked",
                "agreement_status": "blocked",
                "drafter": rep,
                "mismatch_checker": None,
                "gates": {"passed": True},
                "metrics": {"total_latency_ms": 0},
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )
        self.assertEqual(metric["failure_reason"], "secret_unavailable")
        self.assertFalse(metric["dead_model"])
        self.assertNotIn(metric["failure_reason"], {"connection_refused", "endpoint_unreachable"})


if __name__ == "__main__":
    unittest.main()
