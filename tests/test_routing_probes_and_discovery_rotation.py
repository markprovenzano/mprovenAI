"""Unit tests for reviewer routing, local sampling, fault probes, and discovery rotation."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.contracts import EnvSecretResolver, build_model_request_from_catalog
from adapters.eval_parts.cli import build_eval_sweep_arg_parser
from adapters.eval_parts.execution.runner import run_eval_sweep
from adapters.eval_parts.faults.failure_reasons import extract_http_diagnostics
from adapters.eval_parts.faults.quarantine import is_dead_model_error
from adapters.eval_parts.scheduling.exploration import (
    is_chat_capable_model,
    parse_capacity_split,
    plan_exploration_rotation,
)
from adapters.eval_parts.scoring.digest import summarize_sweep_results
from adapters.eval_parts.scoring.metrics import extract_run_metric
from adapters.eval_parts.scoring.scoreboard import format_actionable_scoreboard
from adapters.model_check_parts.fault_attribution import (
    FAULT_INTERNAL_ADAPTER,
    FAULT_INTERNAL_PARAM,
    FAULT_INTERNAL_ROUTING,
    FAULT_SKIPPED_BUDGET,
    FAULT_SKIPPED_COOLING,
    FAULT_UPSTREAM_DEPRECATED,
)
from adapters.model_check_parts.reports import format_doctor_summary, format_model_check_summary
from adapters.model_check_parts.reviewer_routing import select_cross_provider_reviewers
from adapters.model_check_parts.runner import run_model_check
from adapters.onboarding_parts.discovery import run_runtime_doctor
from adapters.onboarding_parts.provider_cache import (
    format_provider_discovery_line,
    load_provider_models_cache,
    provider_cache_key,
)
from adapters.onboarding_parts.provider_discovery import discover_cloud_provider_models
from adapters.transport import GenericCatalogModelAdapter, HttpTransportResponse
from adapters.transport_parts.status import extract_http_error_detail
from adapters.triage_parts.draft import stage_catalog_batch
from adapters.triage_parts.items import make_item
from adapters.triage_parts.routing import choose_triage_panel

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice


def _base_slot(**extra: Any) -> dict[str, Any]:
    return {
        "model_id": "synth_slot",
        "provider": "synth_prov_a",
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://alpha.example.invalid/v1",
        "upstream_model": "synth-model-a",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "secret_ref": "secret://local_env/workspace/alpha_key",
        "fallback_chain": [],
        "context_window": 32768,
        "max_output_tokens": 4096,
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "reasoning_effort": "low",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "tier": "balanced",
        "privacy_tier": "cloud_zero_retention",
        "rpm_limit": 40,
        "tpm_limit": 200000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 60,
        "status": "planned",
        **extra,
    }


class ReviewerEligibilityRankingAndFailoverTests(unittest.TestCase):
    """Verify configured-slot filtering, Pareto-over-static-RPM ranking, and reviewer failover."""

    def test_excludes_unconfigured_templates_and_ranks_pareto_above_static_rpm(self) -> None:
        models = {
            "models": [
                _base_slot(
                    model_id="synth_drafter",
                    provider="prov_a",
                    endpoint_url="https://a.invalid/v1",
                    upstream_model="synth-a",
                    rpm_limit=60,
                ),
                _base_slot(
                    model_id="synth_template_null_ep",
                    provider="prov_template",
                    endpoint_url=None,
                    upstream_model=None,
                    rpm_limit=500,
                ),
                _base_slot(
                    model_id="synth_verified_pareto",
                    provider="prov_b",
                    endpoint_url="https://b.invalid/v1",
                    upstream_model="synth-b",
                    rpm_limit=15,
                    quota_pool_key="prov_b:shared",
                ),
                _base_slot(
                    model_id="synth_untested_high_rpm",
                    provider="prov_c",
                    endpoint_url="https://c.invalid/v1",
                    upstream_model="synth-c",
                    rpm_limit=240,
                    quota_pool_key="prov_c:shared",
                ),
            ]
        }
        feedback = {
            "pareto_frontier": ["synth_verified_pareto"],
            "slot_outcomes": {
                "synth_verified_pareto": {
                    "sample_count": 8,
                    "pass_rate": 1.0,
                    "health_status": "healthy",
                }
            },
        }
        picked = select_cross_provider_reviewers(
            drafter_slot_id="synth_drafter",
            models_catalog=models,
            onboarding_profiles={"profiles": []},
            feedback=feedback,
            quota_state={},
            count=2,
            now=1000.0,
        )
        self.assertEqual(
            [r["slot_id"] for r in picked],
            [
                "synth_verified_pareto",
                "synth_untested_high_rpm",
            ],
        )
        self.assertNotIn("synth_template_null_ep", [r["slot_id"] for r in picked])

        # Cooling pool pushes verified slot behind open slot.
        cooled_quota = {"pools": {"prov_b:shared": {"cooldown_until": 2000.0, "pressure_count": 1}}}
        picked_cooled = select_cross_provider_reviewers(
            drafter_slot_id="synth_drafter",
            models_catalog=models,
            onboarding_profiles={"profiles": []},
            feedback=feedback,
            quota_state=cooled_quota,
            count=1,
            now=1000.0,
        )
        self.assertEqual(picked_cooled[0]["slot_id"], "synth_untested_high_rpm")

        # choose_triage_panel also excludes template placeholders and returns failover list.
        panel = choose_triage_panel(
            models,
            {"routers": []},
            onboarding_profiles={"profiles": []},
            feedback=feedback,
            quota_state={},
            drafter_slot_id="synth_drafter",
            stakes="low",
            now=1000.0,
        )
        self.assertNotIn("synth_template_null_ep", panel["ranked_slots"])
        self.assertEqual(panel["reviewers"][0]["slot_id"], "synth_verified_pareto")
        self.assertEqual(panel["fallback_reviewers"][0]["slot_id"], "synth_untested_high_rpm")

    def test_triage_audit_panel_fails_over_on_transport_or_unparsed_and_preserves_attribution(
        self,
    ) -> None:
        item = make_item(
            source_type="path",
            source_ref="idea.md",
            title="Synth Extraction Tool",
            raw_text="Extracts structured records cleanly.",
        )
        tool_entry = {
            "tool_id": "synth-failover-check",
            "category": "structured_extraction",
            "adapter_type": "library",
            "status": "planned",
            "description": "Extracts structured records from local documents cleanly.",
        }
        calls: list[tuple[str, str]] = []

        def complete(slot_id: str, _prompt: str, stage: str) -> str:
            calls.append((slot_id, stage))
            if stage == "draft":
                return json.dumps({"tools": [tool_entry]})
            if stage == "check" and slot_id == "slot_rev_broken":
                raise RuntimeError("synthetic transport failure")
            if stage == "check" and slot_id == "slot_rev_unparsed":
                return "not json"
            return json.dumps(
                {
                    "verdict": "approved",
                    "checklist_evidence": [
                        {
                            "check_id": "contradiction_scan",
                            "status": "pass",
                            "entry_id": "synth-failover-check",
                            "evidence": "Verified clean slug and safe read-only defaults.",
                        }
                    ],
                    "defects": [],
                    "plain_english_summary": "Aligned.",
                }
            )

        staged = stage_catalog_batch(
            [item],
            ("slot_draft", "slot_rev_broken", "slot_rev_unparsed", "slot_rev_ok"),
            complete,
            Path("."),
            ("existing", "## Envelope"),
            reviewer_slots=[{"slot_id": "slot_rev_broken", "provider": "prov_beta"}],
            fallback_reviewers=[
                {"slot_id": "slot_rev_unparsed", "provider": "prov_gamma"},
                {"slot_id": "slot_rev_ok", "provider": "prov_delta"},
            ],
            provider_by_slot={
                "slot_draft": "prov_alpha",
                "slot_rev_broken": "prov_beta",
                "slot_rev_unparsed": "prov_gamma",
                "slot_rev_ok": "prov_delta",
            },
            stakes="low",
            reviewer_count=1,
        )
        self.assertTrue(staged["staged"], staged)
        self.assertEqual(staged["participants"]["drafter"]["slot_id"], "slot_draft")
        self.assertEqual(staged["participants"]["reviewers"][0]["slot_id"], "slot_rev_ok")
        self.assertEqual(staged["participants"]["reviewers"][0]["provider"], "prov_delta")
        self.assertEqual(staged["participants"]["reviewers"][0]["verdict"], "approved")


class LocalSamplingAndOllamaContextAdvisoryTests(unittest.TestCase):
    """Verify official local sampling defaults, top_k wiring, and doctor context advisory."""

    def test_local_catalog_slots_use_official_sampling_and_valid_reasoning_effort(self) -> None:
        loaded, err = load_catalog_payload(Path("catalogs/models.json"))
        self.assertIsNone(err)
        assert loaded is not None
        by_id = {m["model_id"]: m for m in loaded["models"]}
        for sid in ("local_ollama_qwen3_8_27b", "local_ollama_muse_glimmer_1_5"):
            entry = by_id[sid]
            self.assertIsInstance(entry["temperature"], int | float)
            self.assertGreater(float(entry["temperature"]), 0.0)
            self.assertLessEqual(float(entry["temperature"]), 2.0)
            self.assertIsInstance(entry["top_p"], int | float)
            self.assertGreater(float(entry["top_p"]), 0.0)
            self.assertLessEqual(float(entry["top_p"]), 1.0)
            if entry.get("top_k") is not None:
                self.assertIsInstance(entry["top_k"], int)
                self.assertGreaterEqual(int(entry["top_k"]), 1)
            self.assertIn(entry["reasoning_effort"], {"low", "medium", "high"})

        synth_slot = _base_slot(
            model_id="synth_local_sampling",
            provider="local_gpu",
            adapter_type="ollama",
            endpoint_url="http://localhost:11434/v1",
            upstream_model="synth-local-model",
            secret_ref=None,
            auth_header=None,
            auth_scheme=None,
            privacy_tier="local_only",
            temperature=0.85,
            top_p=0.92,
            top_k=48,
            reasoning_effort="medium",
        )
        req = build_model_request_from_catalog(synth_slot, {"step": "init"})
        self.assertEqual(req.top_k, 48)
        adapter = GenericCatalogModelAdapter.for_catalog_models({"models": [synth_slot]})
        payload = adapter.build_request_payload(req)
        self.assertEqual(payload["top_k"], 48)
        self.assertEqual(payload["temperature"], 0.85)
        self.assertEqual(payload["top_p"], 0.92)

    def test_doctor_emits_affirmative_ollama_context_advisory_when_unset_or_small(self) -> None:
        local_cat = {
            "models": [
                _base_slot(
                    model_id="synth_local_ollama",
                    provider="local_gpu",
                    adapter_type="ollama",
                    endpoint_url="http://localhost:11434/v1",
                    upstream_model="synth-local-tag",
                    secret_ref=None,
                    auth_header=None,
                    auth_scheme=None,
                    privacy_tier="local_only",
                    rpm_limit=0,
                    tpm_limit=0,
                )
            ]
        }
        sec_cat = {"adapters": [{"id": "local_env", "status": "active", "preference_rank": 1}]}

        def local_probe(_u: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            return HttpTransportResponse(
                200, json.dumps({"data": [{"id": "synth-local-tag"}]}), {}, latency_ms=5
            )

        unset_doc = run_runtime_doctor(
            local_cat,
            secrets_catalog=sec_cat,
            onboarding_profiles={"profiles": []},
            probe_transport=local_probe,
            env_getter={}.get,
            discover_cloud_models=False,
        )
        self.assertIn("OLLAMA_CONTEXT_LENGTH", unset_doc["ollama_context_advisory"])
        card = format_doctor_summary(unset_doc)
        self.assertIn("OLLAMA_CONTEXT_LENGTH", card)
        self.assertEqual(negative_framing_detector(card), [])

        small_doc = run_runtime_doctor(
            local_cat,
            secrets_catalog=sec_cat,
            onboarding_profiles={"profiles": []},
            probe_transport=local_probe,
            env_getter={"OLLAMA_CONTEXT_LENGTH": "4096"}.get,
            discover_cloud_models=False,
        )
        self.assertIn("4096", small_doc["ollama_context_advisory"])

        large_doc = run_runtime_doctor(
            local_cat,
            secrets_catalog=sec_cat,
            onboarding_profiles={"profiles": []},
            probe_transport=local_probe,
            env_getter={"OLLAMA_CONTEXT_LENGTH": "32768"}.get,
            discover_cloud_models=False,
        )
        self.assertIsNone(large_doc["ollama_context_advisory"])


class FaultAttributionAndReadableErrorsTests(unittest.TestCase):
    """Verify JSON error detail extraction and control + sibling fault attribution probes."""

    def test_extracts_json_error_detail_before_truncating_and_redacts_secrets(self) -> None:
        raw_secret = "".join(["nvapi-", "X" * 24])
        body = json.dumps(
            {
                "status": 400,
                "title": "Bad Request",
                "detail": (
                    f"Parameter 'response_format' json_schema is unsupported for this route "
                    f"(token {raw_secret}); use plain chat completion payload."
                ),
            }
        )
        detail = extract_http_error_detail(body)
        self.assertIn("Parameter 'response_format' json_schema is unsupported", detail)
        self.assertNotIn('"detail":', detail)
        self.assertNotIn(raw_secret, detail)
        self.assertLessEqual(len(detail), 240)

        code, diag = extract_http_diagnostics(
            {"error": {"status_code": 400, "failure_id": "internal_param_error", "detail": body}}
        )
        self.assertEqual(code, 400)
        assert diag is not None
        self.assertIn("Parameter 'response_format' json_schema is unsupported", diag)

    def test_control_and_sibling_probes_distinguish_internal_vs_deprecated_and_skip_cooling(
        self,
    ) -> None:
        models = {
            "models": [
                _base_slot(
                    model_id="synth_target",
                    provider="prov_x",
                    endpoint_url="https://x.invalid/v1",
                    upstream_model="synth-target",
                    quota_pool_key="prov_x:shared",
                ),
                _base_slot(
                    model_id="synth_sibling",
                    provider="prov_x",
                    endpoint_url="https://x.invalid/v1",
                    upstream_model="synth-sibling",
                    quota_pool_key="prov_x:shared",
                ),
            ]
        }
        resolver = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_ALPHA_KEY": "synth-tok"}.get
        )

        # 1. HTTP 400 passes minimal 8-token control probe -> INTERNAL_PARAM (not dead model!)
        payloads_seen: list[dict[str, Any]] = []

        def transport_param_err(
            _u: str, _h: Mapping[str, str], body: bytes, _t: int
        ) -> HttpTransportResponse:
            req_body = json.loads(body.decode("utf-8"))
            payloads_seen.append(req_body)
            if "response_format" in req_body:
                return HttpTransportResponse(
                    400,
                    json.dumps(
                        {
                            "status": 400,
                            "title": "Bad Request",
                            "detail": "response_format unsupported",
                        }
                    ),
                    {},
                )
            return HttpTransportResponse(
                200,
                json.dumps({"choices": [{"message": {"content": "OK"}}]}),
                {},
            )

        rep_param = run_model_check(
            "synth_target",
            "Draft JSON.",
            models_catalog=models,
            secret_resolver=resolver,
            expect_json=True,
            http_transport=transport_param_err,
        )
        self.assertEqual(rep_param["error"]["fault_class"], FAULT_INTERNAL_PARAM)
        self.assertEqual(rep_param["error"]["failure_id"], "internal_param_error")
        self.assertFalse(is_dead_model_error(rep_param))
        self.assertEqual(len(payloads_seen), 2)
        self.assertNotIn("response_format", payloads_seen[1])
        self.assertEqual(payloads_seen[1]["max_tokens"], 8)
        card = format_model_check_summary(rep_param)
        self.assertIn("INTERNAL_PARAM", card)
        self.assertIn("response_format unsupported", card)

        # 2. HTTP 404 control fails 404, sibling passes 200 -> UPSTREAM_MODEL_DEPRECATED
        def transport_deprecated(
            _u: str, _h: Mapping[str, str], body: bytes, _t: int
        ) -> HttpTransportResponse:
            req_body = json.loads(body.decode("utf-8"))
            if req_body.get("model") == "synth-sibling":
                return HttpTransportResponse(
                    200, json.dumps({"choices": [{"message": {"content": "OK"}}]}), {}
                )
            return HttpTransportResponse(
                404, json.dumps({"error": {"message": "model synth-target not found"}}), {}
            )

        rep_dep = run_model_check(
            "synth_target",
            "Draft.",
            models_catalog=models,
            secret_resolver=resolver,
            http_transport=transport_deprecated,
        )
        self.assertEqual(rep_dep["error"]["fault_class"], FAULT_UPSTREAM_DEPRECATED)
        self.assertTrue(is_dead_model_error(rep_dep))

        # 3. Both target and sibling return 404 -> INTERNAL_ROUTING (not dead model)
        rep_route = run_model_check(
            "synth_target",
            "Draft.",
            models_catalog=models,
            secret_resolver=resolver,
            http_transport=lambda _u, _h, _b, _t: HttpTransportResponse(
                404, json.dumps({"detail": "route /chat/completions missing"}), {}
            ),
        )
        self.assertEqual(rep_route["error"]["fault_class"], FAULT_INTERNAL_ROUTING)
        self.assertFalse(is_dead_model_error(rep_route))

        # 4. Both target and sibling return 422 -> INTERNAL_ADAPTER (not dead model)
        rep_adapt = run_model_check(
            "synth_target",
            "Draft.",
            models_catalog=models,
            secret_resolver=resolver,
            http_transport=lambda _u, _h, _b, _t: HttpTransportResponse(
                422, json.dumps({"detail": [{"msg": "missing required header"}]}), {}
            ),
        )
        self.assertEqual(rep_adapt["error"]["fault_class"], FAULT_INTERNAL_ADAPTER)
        self.assertFalse(is_dead_model_error(rep_adapt))

        # 5. Cooling pool skips probes cleanly (0 extra probes)
        cooling_calls = 0

        def transport_cooling(
            _u: str, _h: Mapping[str, str], _b: bytes, _t: int
        ) -> HttpTransportResponse:
            nonlocal cooling_calls
            cooling_calls += 1
            return HttpTransportResponse(400, json.dumps({"detail": "bad param"}), {})

        rep_cool = run_model_check(
            "synth_target",
            "Draft.",
            models_catalog=models,
            secret_resolver=resolver,
            quota_state={"pools": {"prov_x:shared": {"cooldown_until": 9_999_999_999.0}}},
            http_transport=transport_cooling,
        )
        self.assertEqual(cooling_calls, 1)
        self.assertEqual(rep_cool["error"]["fault_class"], FAULT_SKIPPED_COOLING)

        # 6. Probe budget 0 skips probes cleanly
        rep_budget = run_model_check(
            "synth_target",
            "Draft.",
            models_catalog=models,
            secret_resolver=resolver,
            probe_budget=0,
            http_transport=lambda _u, _h, _b, _t: HttpTransportResponse(
                400, json.dumps({"detail": "bad param"}), {}
            ),
        )
        self.assertEqual(rep_budget["error"]["fault_class"], FAULT_SKIPPED_BUDGET)

        # 7. Eval sweep metrics & scoreboard surface INTERNAL_PARAM cleanly
        metric = extract_run_metric(
            {
                "pass_index": 1,
                "tested_role": "drafter",
                "slot_id": "synth_target",
                "checker_slot_id": "synth_sibling",
                "case": {"case_id": "c1"},
            },
            {
                "status": "blocked",
                "agreement_status": "blocked",
                "drafter": rep_param,
                "mismatch_checker": {"status": "ok"},
                "gates": {"passed": True},
                "metrics": {},
                "rl_trajectory_record": {"reward_signal": -1.0},
            },
        )
        self.assertEqual(metric["fault_class"], FAULT_INTERNAL_PARAM)
        self.assertFalse(metric["dead_model"])
        summary = summarize_sweep_results([metric])
        board = format_actionable_scoreboard({"summary": summary, "runs": [metric]})
        self.assertIn("[INTERNAL_PARAM]", board)


class DiscoveryGapsAndExplorationRotationTests(unittest.TestCase):
    """Verify PR #134 discovery gap fixes, 80/15/5 rotating exploration, and roadmap sync."""

    def test_composite_key_health_paths_reappeared_retired_and_partial_listing_guard(self) -> None:
        catalog = {
            "models": [
                _base_slot(
                    model_id="synth_ep_one",
                    provider="prov_multi",
                    endpoint_url="https://ep1.invalid/v1",
                    upstream_model="multi/active-1",
                    health_paths=["/custom/models"],
                ),
                _base_slot(
                    model_id="synth_ep_two",
                    provider="prov_multi",
                    endpoint_url="https://ep2.invalid/v1",
                    upstream_model="multi/active-2",
                    health_paths=["/v2/list"],
                ),
            ]
        }
        resolver = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_ALPHA_KEY": "synth-tok"}.get
        )
        seen_urls: list[str] = []
        ep1_payload = [
            {"id": "multi/active-1"},
            {"id": "multi/retired-back"},
            {"id": "multi/new-1"},
            {"id": "multi/new-2"},
            {"id": "multi/new-3"},
            {"id": "multi/new-4"},
        ]

        def probe(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            seen_urls.append(url)
            if "ep1.invalid" in url:
                return HttpTransportResponse(200, json.dumps({"data": ep1_payload}), {})
            return HttpTransportResponse(
                200, json.dumps({"data": [{"id": "multi/active-2"}, {"id": "multi/ep2-new"}]}), {}
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            retired_path = root / "models_retired.json"
            retired_path.write_text(
                json.dumps(
                    {
                        "retired_models": [
                            {
                                "slot_id": "synth_ret",
                                "provider": "prov_multi",
                                "upstream_model": "multi/retired-back",
                                "retired_reason": "deprecated_or_unavailable",
                                "retired_at": "2026-12-20",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cache_path = root / "ledger" / "provider_models_cache.json"
            first = discover_cloud_provider_models(
                catalog,
                secret_resolver=resolver,
                retired_models_path=retired_path,
                cache_path=cache_path,
                probe_transport=probe,
                clock=lambda: 1_700_000_000.0,
            )
            self.assertEqual(first["providers_checked"], 2)
            self.assertIn("https://ep1.invalid/v1/custom/models", seen_urls)
            self.assertIn("https://ep2.invalid/v1/v2/list", seen_urls)
            self.assertEqual(first["total_reappeared_retired"], 1)
            self.assertEqual(
                first["reappeared_retired_models"][0]["models"], ["multi/retired-back"]
            )
            self.assertFalse(first["catalogs_mutated"])
            line = format_provider_discovery_line(first)
            assert line is not None
            self.assertIn("reappeared retired: 1", line)
            self.assertEqual(negative_framing_detector(line), [])

            cached = load_provider_models_cache(cache_path)["providers"]
            self.assertIn(provider_cache_key("prov_multi", "https://ep1.invalid/v1"), cached)
            self.assertIn(provider_cache_key("prov_multi", "https://ep2.invalid/v1"), cached)

            # >50% partial-listing drop on refresh retains previous 6-model cache!
            ep1_payload[:] = [{"id": "multi/active-1"}, {"id": "multi/new-1"}]
            second = discover_cloud_provider_models(
                catalog,
                secret_resolver=resolver,
                retired_models_path=retired_path,
                cache_path=cache_path,
                refresh=True,
                probe_transport=probe,
                clock=lambda: 1_700_000_100.0,
            )
            self.assertEqual(second["partial_listings_rejected"], 1)
            ep1_key = provider_cache_key("prov_multi", "https://ep1.invalid/v1")
            self.assertEqual(
                len(
                    load_provider_models_cache(cache_path)["providers"][ep1_key][
                        "discovered_models"
                    ]
                ),
                6,
            )

    def test_bounded_80_15_5_exploration_rotation_skips_cooling_and_recommends_onboarding(
        self,
    ) -> None:
        self.assertEqual(parse_capacity_split("80/15/5"), (80, 15, 5))
        with self.assertRaises(ValueError):
            parse_capacity_split("50/50/10")
        self.assertFalse(is_chat_capable_model("nvidia/nv-embedqa-e5-v5"))
        self.assertFalse(is_chat_capable_model("openai/whisper-large-v3"))
        self.assertTrue(is_chat_capable_model("vendor-x/reasoning-70b-instruct"))

        args = build_eval_sweep_arg_parser().parse_args(
            ["--explore-discovered", "--explore-split", "80/15/5", "--explore-max-candidates", "3"]
        )
        self.assertTrue(args.explore_discovered)
        self.assertEqual(args.explore_split, "80/15/5")

        models = {
            "models": [
                _base_slot(
                    model_id="synth_nim",
                    provider="nvidia_nim",
                    endpoint_url="https://nim.invalid/v1",
                    upstream_model="nim/established-1",
                    quota_pool_key="nim:shared",
                ),
                _base_slot(
                    model_id="synth_or",
                    provider="openrouter",
                    endpoint_url="https://or.invalid/v1",
                    upstream_model="openrouter/free",
                    quota_pool_key="or:shared",
                ),
                _base_slot(
                    model_id="synth_cooled",
                    provider="prov_cooled",
                    endpoint_url="https://cooled.invalid/v1",
                    upstream_model="cooled/base",
                    quota_pool_key="cooled:shared",
                ),
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "ledger" / "provider_models_cache.json"
            state_path = root / "ledger" / "explore_rotation_state.json"
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "ttl_seconds": 86400,
                        "providers": {
                            "nvidia_nim|https://nim.invalid/v1": {
                                "provider": "nvidia_nim",
                                "endpoint_url": "https://nim.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "nim/established-1",
                                    "vendor-x/embed-v2",
                                    "vendor-x/chat-alpha-70b",
                                    "vendor-y/chat-beta-32b",
                                ],
                            },
                            "openrouter|https://or.invalid/v1": {
                                "provider": "openrouter",
                                "endpoint_url": "https://or.invalid/v1",
                                "reachable": True,
                                "discovered_models": [
                                    "openrouter/free",
                                    "vendor-z/paid-model",
                                    "vendor-z/open-chat:free",
                                ],
                            },
                            "prov_cooled|https://cooled.invalid/v1": {
                                "provider": "prov_cooled",
                                "endpoint_url": "https://cooled.invalid/v1",
                                "reachable": True,
                                "discovered_models": ["cooled/base", "cooled/new-chat"],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            quota = {"pools": {"cooled:shared": {"cooldown_until": 9_999_999_999.0}}}
            plan1 = plan_exploration_rotation(
                models,
                ["synth_nim", "synth_or", "synth_cooled"],
                established_count=3,
                split_spec="80/15/5",
                max_candidates=2,
                max_iterations=20,
                workspace_root=root,
                provider_cache_path=cache_path,
                explore_state_path=state_path,
                quota_state=quota,
                now=1000.0,
            )
            self.assertEqual(plan1["skipped_cooling_providers"], ["prov_cooled"])
            self.assertEqual(len(plan1["explore_variants"]), 2)
            sampled_models_1 = {v["upstream_model"] for v in plan1["explore_variants"]}
            self.assertEqual(
                sampled_models_1, {"vendor-x/chat-alpha-70b", "vendor-z/open-chat:free"}
            )
            self.assertFalse(plan1["catalogs_mutated"])

            # Second rotation advances NVIDIA NIM cursor to vendor-y/chat-beta-32b!
            plan2 = plan_exploration_rotation(
                models,
                ["synth_nim", "synth_or", "synth_cooled"],
                established_count=3,
                split_spec="80/15/5",
                max_candidates=2,
                max_iterations=20,
                workspace_root=root,
                provider_cache_path=cache_path,
                explore_state_path=state_path,
                quota_state=quota,
                now=1001.0,
            )
            nim_pick_2 = [
                v["upstream_model"]
                for v in plan2["explore_variants"]
                if v["provider"] == "nvidia_nim"
            ]
            self.assertEqual(nim_pick_2, ["vendor-y/chat-beta-32b"])

            # End-to-end eval_sweep with --explore-discovered emits [ONBOARD_CANDIDATE]
            def fake_doctor(*_a: Any, **_k: Any) -> dict[str, Any]:
                return {
                    "status": "ready_cloud_only",
                    "ready_local_slots": [],
                    "ready_cloud_slots": ["synth_nim", "synth_or"],
                    "paused_slots": [],
                    "slot_diagnostics": [],
                    "usage_snapshot": None,
                }

            def fake_loop(_p: str, _i: str, **kw: Any) -> dict[str, Any]:
                return {
                    "status": "ok",
                    "agreement_status": "agreed",
                    "drafter": {
                        "status": "ok",
                        "model_id": kw["drafter_slot_id"],
                        "upstream_model": (kw.get("drafter_overrides") or {}).get("upstream_model"),
                        "latency_ms": 120,
                        "input_tokens": 20,
                        "output_tokens": 15,
                    },
                    "mismatch_checker": {
                        "status": "ok",
                        "model_id": kw["checker_slot_id"],
                        "parsed_json": {
                            "verdict": "approved",
                            "mismatches": [],
                            "unverified_claims": [],
                            "scope_violations": [],
                            "blocking_gate_ids": [],
                            "confidence": 0.95,
                            "plain_english_summary": "Aligned.",
                        },
                    },
                    "gates": {"passed": True},
                    "metrics": {"total_latency_ms": 120},
                    "rl_trajectory_record": {"reward_signal": 1.0},
                }

            sweep = run_eval_sweep(
                models_catalog=models,
                doctor_runner=fake_doctor,
                gate_loop_runner=fake_loop,
                explore_discovered=True,
                explore_split="80/15/5",
                explore_max_candidates=2,
                provider_cache_path=cache_path,
                explore_state_path=root / "ledger" / "state2.json",
                quota_state=quota,
                max_cases=1,
            )
            self.assertFalse(sweep["catalogs_mutated"])
            self.assertTrue(sweep["exploration"]["enabled"])
            self.assertTrue(
                any(r.startswith("[ONBOARD_CANDIDATE]") for r in sweep["recommendations"])
            )
            board = format_actionable_scoreboard(sweep)
            self.assertIn("Exploration rotation (80/15/5):", board)

    def test_roadmap_delta_audit_slices_and_handoff_structure(self) -> None:
        handoff_text = Path("HANDOFF.md").read_text(encoding="utf-8")
        for heading in (
            "## Current repository state",
            "## Key design decisions for fresh sessions",
            "## Checks",
            "## Transition note",
            "## Fresh-session starter",
        ):
            self.assertIn(heading, handoff_text)
        state_section = handoff_text.split("## Current repository state", 1)[1].split("\n## ", 1)[0]
        state_bullets = [ln for ln in state_section.splitlines() if ln.strip().startswith("- ")]
        self.assertTrue(state_bullets, "HANDOFF.md Current repository state requires bullets")
        normalized_handoff = handoff_text.replace("\\", "/")
        for required_path in (
            "docs/architecture.md",
            "docs/adapters-reference.md",
            "GLOSSARY.md",
            "catalogs/roadmap.json",
            "scripts/run_quiet_checks.ps1",
        ):
            self.assertIn(required_path, normalized_handoff)
            self.assertTrue(Path(required_path).exists(), required_path)
        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        open_ids = {s["slice_id"] for s in roadmap["slices"]}
        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        done_by_id = {s["slice_id"]: s for s in completed["completed_slices"]}
        all_ids = open_ids | set(done_by_id)
        for slug in (
            "eval-gate-ratchet-canaries-and-guards",
            "eval-verifier-bias-and-silent-drift-guards",
            "orch-bounded-task-graph-worktrees",
        ):
            self.assertIn(slug, all_ids)
        self.assertNotIn("routing-24h-endpoint-discovery-rotation", open_ids)
        self.assertIn("routing-24h-endpoint-discovery-rotation", done_by_id)
        self.assertEqual(
            done_by_id["routing-24h-endpoint-discovery-rotation"].get("merged_commit"),
            "f43fdfe",
        )
        self.assertIn("eval-golden-trajectories", done_by_id)
        self.assertNotIn("eval-golden-trajectories", open_ids)
        next_slice = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIsNotNone(next_slice)
        self.assertIn(next_slice["slice_id"], open_ids)
        self.assertIn(next_slice["priority_tier"], {"immediate", "near_term", "later"})


if __name__ == "__main__":
    unittest.main()
