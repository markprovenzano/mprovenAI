"""Anti-mock regression proofs 3 & 4: drain pre-flight gate and secret_unavailable."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.contracts import EnvSecretResolver, SecretResolverRegistry, SecretValue
from adapters.eval_parts.metrics import extract_run_metric
from adapters.eval_sweep import run_eval_sweep
from adapters.model_check_parts.runner import run_model_check
from adapters.quota_engine.catalog import load_provider_quotas_catalog
from adapters.quota_engine.drain.modes import (
    build_default_drain_job_runner,
    format_drain_plan,
    format_morning_brief_markdown,
)
from adapters.quota_engine.drain.planner import build_drain_plan, run_drain_session
from adapters.quota_engine.drain.preflight import _unauth_reason
from adapters.quota_engine.engine import UnifiedQuotaEngine
from adapters.quota_engine.sqlite_store import RuntimeStateStore
from adapters.secret_parts.bitwarden import BitwardenCommandResult, BitwardenSecretResolver
from adapters.transport import GenericCatalogModelAdapter, HttpTransportResponse
from tests.test_lineage_aware_checker_selection import _local_slot, _slot, _synth_quota_catalog

_SYNTH_SECRET_A = "".join(["synth-part-a-", "7" * 16])
_SYNTH_SECRET_KEY = "".join(["synth-key-tok-", "8" * 16])
_APPROVED_VERDICT = json.dumps(
    {
        "verdict": "approved",
        "agreed": True,
        "mismatches": [],
        "unverified_claims": [],
        "scope_violations": [],
        "blocking_gate_ids": [],
        "confidence": 0.95,
        "plain_english_summary": "Draft aligns with requirements.",
    }
)
_MINI_BENCHMARKS: dict[str, Any] = {
    "suites": [{"suite_id": "synth_mini", "domain": "synth", "status": "active"}],
    "cases": [
        {
            "case_id": "synth_ok_case",
            "suite_id": "synth_mini",
            "split": "dev",
            "status": "active",
            "step_name": "eval_synth_ok",
            "prompt": "Return compact status JSON.",
            "input_text": "Status check.",
            "checker_prompt": "Audit draft alignment.",
            "rubric": {"checks": [{"check_id": "has_ok", "grader": "regex", "pattern": "ready"}]},
        }
    ],
}


def _locked_vault_fixture(
    case: unittest.TestCase,
) -> tuple[
    datetime,
    UnifiedQuotaEngine,
    dict[str, Any],
    dict[str, Any],
    Callable[[str], str | None],
    SecretResolverRegistry,
]:
    now = datetime(2026, 12, 31, 22, 0, 0, tzinfo=UTC)
    store = RuntimeStateStore(db_path=":memory:")
    case.addCleanup(store.close)
    engine = UnifiedQuotaEngine(
        catalog=load_provider_quotas_catalog(payload=_synth_quota_catalog()),
        store=store,
        clock=lambda: now,
    )
    models = {
        "models": [
            _slot(
                "synth_cloud_locked",
                provider="synth_cloud_a",
                upstream_model="synth-org/synth-beta-70b",
                secret_ref="secret://bitwarden/workspace/synth_locked",
            ),
            _local_slot("synth_local_a", "synth-alpha:8b"),
            _local_slot("synth_local_b", "synth-gamma:14b"),
        ]
    }
    ad = {"status": "active", "allowed_environments": ["local"]}
    secrets_cat = {
        "adapters": [
            {"id": "bitwarden", "preference_rank": 1, **ad},
            {"id": "local_env", "preference_rank": 3, **ad},
        ]
    }
    dummy_env = {"BW_SESSION": "dummy-nonempty-token"}.get
    locked_bw = BitwardenSecretResolver(
        command_runner=lambda _a: BitwardenCommandResult(0, json.dumps({"status": "locked"}), ""),
        session_getter=dummy_env,
    )
    reg = SecretResolverRegistry([locked_bw, EnvSecretResolver(env_getter=lambda _k: None)])
    return now, engine, models, secrets_cat, dummy_env, reg


class TestProof3DrainPreflightReadinessGate(unittest.TestCase):
    """Drain excludes unready cloud slots at pre-flight, avoids sleeping, and runs local."""

    def test_locked_vault_with_dummy_bw_session_skips_cloud_and_runs_local_without_sleep(
        self,
    ) -> None:
        now, engine, models, secrets_cat, dummy_env, reg = _locked_vault_fixture(self)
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
        self.assertEqual((plan["expiring_first_wave"], plan["standard_cloud_wave"]), ([], []))
        self.assertEqual(
            [r["slot_id"] for r in plan["local_lanes"]], ["synth_local_a", "synth_local_b"]
        )
        self.assertEqual(
            [s["slot_id"] for s in plan["skipped_unauthenticated_slots"]], ["synth_cloud_locked"]
        )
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
            for txt in (format_drain_plan(summary), format_morning_brief_markdown(summary)):
                self.assertIn("Skipped (Credentials Unset / Vault Unauthenticated)", txt)
                self.assertIn("synth_cloud_locked", txt)
            self.assertEqual(sleeps, [])
            self.assertEqual(len(executed), 2)

    def test_real_default_runner_local_only_fallback_and_same_family_block(self) -> None:
        now, engine, models, secrets_cat, dummy_env, reg = _locked_vault_fixture(self)
        seen_models: list[str] = []

        def _probe(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            body = {"data": [{"id": "synth-alpha:8b"}, {"id": "synth-gamma:14b"}]}
            return HttpTransportResponse(
                200 if "localhost" in url else 503,
                json.dumps(body),
                {"Content-Type": "application/json"},
                5,
            )

        def _http(_u: str, _h: Mapping[str, str], body: bytes, _t: int) -> HttpTransportResponse:
            req = json.loads(body.decode("utf-8"))
            seen_models.append(str(req.get("model") or ""))
            msgs = json.dumps(req.get("messages") or [])
            txt = (
                _APPROVED_VERDICT
                if ("AuditVerdict" in msgs or "plain_english_summary" in msgs)
                else '{"summary":"ok","status":"ready","next_action":"proceed"}'
            )
            resp = {
                "choices": [{"message": {"content": txt}}],
                "usage": {"prompt_tokens": 16, "completion_tokens": 12},
            }
            return HttpTransportResponse(
                200, json.dumps(resp), {"Content-Type": "application/json"}, 10
            )

        sleeps: list[float] = []
        rt: dict[str, Any] = {
            "http_transport": _http,
            "probe_transport": _probe,
            "secret_resolver": reg,
            "secrets_catalog": secrets_cat,
            "env_getter": dummy_env,
        }
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "traces.jsonl"
            runner = build_default_drain_job_runner(
                mode="calibrate",
                models_catalog=models,
                trajectory_log_path=trace,
                benchmarks_catalog=_MINI_BENCHMARKS,
                **rt,
            )
            summary = run_drain_session(
                engine,
                models,
                mode="calibrate",
                for_duration="4h",
                now=now,
                reports_dir=Path(tmp),
                job_runner=runner,
                sleeper=sleeps.append,
                max_iterations=1,
                secret_resolver=reg,
                secrets_catalog=secrets_cat,
                env_getter=dummy_env,
                warehouse_projector=lambda: {"rows_ingested": 1},
            )
            self.assertEqual(summary["status"], "completed")
            self.assertEqual(
                [s["slot_id"] for s in summary["budget_plan"]["skipped_unauthenticated_slots"]],
                ["synth_cloud_locked"],
            )
            self.assertGreaterEqual(summary["metrics"]["jobs_completed"], 1)
            self.assertEqual(sleeps, [])
            self.assertTrue({"synth-alpha:8b", "synth-gamma:14b"}.issubset(set(seen_models)))
            if trace.is_file():
                self.assertNotIn("distinct_model_family_violation", trace.read_text("utf-8"))
            work_res = build_default_drain_job_runner(mode="work", models_catalog=models, **rt)(
                summary["budget_plan"]["local_lanes"][0]
            )
            self.assertTrue(work_res["succeeded"])
        same_fam = run_eval_sweep(
            explicit_slots=["synth_local_a"],
            checker_slot_id="synth_local_a2",
            passes=1,
            max_cases=1,
            max_concurrency=1,
            benchmark=True,
            benchmarks_catalog=_MINI_BENCHMARKS,
            models_catalog={
                "models": [
                    _local_slot("synth_local_a", "synth-alpha:8b"),
                    _local_slot("synth_local_a2", "synth-alpha:14b"),
                ]
            },
            http_transport=_http,
            probe_transport=_probe,
        )
        self.assertEqual(same_fam["runs"][0]["status"], "blocked")
        self.assertIn("distinct_model_family_violation", json.dumps(same_fam["runs"][0]))

    def test_unauth_reason_prefers_explicit_secret_backend_over_sref_prefix(self) -> None:
        backends = [
            {"adapter_id": "bitwarden", "ready": False},
            {"adapter_id": "os_keyring", "ready": True},
        ]
        reason = _unauth_reason(
            "secret://bitwarden/workspace/synth_key",
            backends,
            {"bitwarden": False, "os_keyring": True},
            preferred_secret_backend="os_keyring",
        )
        self.assertEqual(reason, "credentials unset")
        self.assertNotIn("bitwarden", reason)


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

        resolver: Any = _PartialSecretResolver()
        rep = run_model_check(
            "synth_cf_template",
            "Say ok",
            models_catalog={"models": [slot]},
            secret_resolver=resolver,
            enable_fault_attribution=False,
        )
        self.assertEqual(
            (rep["status"], rep["error"]["failure_id"]), ("error", "secret_unavailable")
        )
        self.assertNotIn(_SYNTH_SECRET_A, json.dumps(rep, default=str))
        self.assertNotIn(_SYNTH_SECRET_KEY, json.dumps(rep, default=str))
        probe = GenericCatalogModelAdapter.for_catalog_models(
            {"models": [slot]}
        ).probe_endpoint_reachability(slot, secret_resolver=resolver)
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


if __name__ == "__main__":
    unittest.main()
