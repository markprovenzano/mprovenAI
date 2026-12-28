"""Unit tests for extended anti_hardcoding_gate, CI canary, -Fast checks, and 24h discovery."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from adapters.cli import build_unified_cli_parser, doctor_argv
from adapters.contracts import EnvSecretResolver
from adapters.model_check_parts.doctor_summary import format_doctor_summary
from adapters.onboarding_parts.discovery import run_runtime_doctor
from adapters.onboarding_parts.model_health import (
    ModelHealthRequest,
    format_model_health_summary,
    maintain_model_slots,
)
from adapters.onboarding_parts.provider_cache import (
    format_provider_discovery_line,
    load_provider_models_cache,
)
from adapters.onboarding_parts.provider_discovery import discover_cloud_provider_models
from adapters.transport import HttpTransportResponse
from scripts import quiet_checks

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import anti_hardcoding_check
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice

_SYNTH_LIVE_MODEL_SNIPPET = """
import unittest
class Sample(unittest.TestCase):
    def test_bad(self):
        self.assertEqual(res["model"], "qwen3:32b")
        self.assertIn("muse-glimmer-1.5:latest", text)
        bad_var = "nvidia/nemotron-3.5-super-vl-120b-a12b"
        self.assertEqual(res["up"], bad_var)
"""

_SYNTH_SAFE_MODEL_SNIPPET = """
import unittest
_SYNTH_LOCAL = "qwen3:32b"
class Sample(unittest.TestCase):
    def test_ok(self):
        synth_cloud = "gemini-3.8-flash"
        self.assertEqual(res["local"], _SYNTH_LOCAL)
        self.assertEqual(res["cloud"], synth_cloud)
        self.assertEqual(res["tag"], "synth_qwen_fixture")
"""

_SYNTH_COUNT_SNIPPET = """
import unittest
from pathlib import Path
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
class Sample(unittest.TestCase):
    def test_counts(self):
        data, _ = load_catalog_payload(Path("catalogs/models.json"))
        models = data["models"]
        self.assertEqual(len(models), 23)
        self.assertGreaterEqual(len(models), 1)
"""


def _synth_cloud_catalog() -> dict[str, Any]:
    base = {
        "adapter_type": "openai_compatible",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "privacy_tier": "cloud_zero_retention",
        "context_window": 128000,
        "max_output_tokens": 4096,
        "supports_structured_outputs": True,
        "supports_tool_calling": True,
        "supports_vision": False,
        "reasoning_effort": "low",
        "cost_per_1m_input": 0.0,
        "cost_per_1m_output": 0.0,
        "tier": "fast",
        "rpm_limit": 30,
        "tpm_limit": 200000,
        "temperature": 0.0,
        "top_p": 1.0,
        "stop_sequences": [],
        "timeout_seconds": 60,
        "fallback_chain": [],
        "status": "planned",
    }
    return {
        "models": [
            {
                **base,
                "model_id": "cloud_alpha_primary",
                "provider": "provider_alpha",
                "endpoint_url": "https://alpha.example.invalid/v1",
                "upstream_model": "alpha/existing-1",
                "secret_ref": "secret://local_env/workspace/alpha_key",
            },
            {
                **base,
                "model_id": "cloud_alpha_sibling",
                "provider": "provider_alpha",
                "endpoint_url": "https://alpha.example.invalid/v1",
                "upstream_model": "alpha/existing-2",
                "secret_ref": "secret://local_env/workspace/alpha_key",
            },
            {
                **base,
                "model_id": "cloud_beta_paused",
                "provider": "provider_beta",
                "endpoint_url": "https://beta.example.invalid/v1",
                "upstream_model": "beta/paused-1",
                "secret_ref": "secret://local_env/workspace/beta_key",
                "status": "paused",
            },
        ]
    }


class AntiHardcodingAndCiCanaryTests(unittest.TestCase):
    """Verify extended anti_hardcoding_gate rules across src/adapters/tests and CI canary env."""

    def test_anti_hardcoding_flags_live_models_and_exact_catalog_counts_in_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            src_dir = root / "src" / "mprovenAI" / "harness"
            tests_dir.mkdir(parents=True)
            src_dir.mkdir(parents=True)

            bad_test = tests_dir / "test_bad_models.py"
            bad_test.write_text(_SYNTH_LIVE_MODEL_SNIPPET, encoding="utf-8")
            hits = anti_hardcoding_check([bad_test], base_dir=root)
            self.assertEqual(len(hits), 3, hits)
            self.assertTrue(any("hardcoded live model" in h for h in hits))

            safe_test = tests_dir / "test_safe_models.py"
            safe_test.write_text(_SYNTH_SAFE_MODEL_SNIPPET, encoding="utf-8")
            self.assertEqual(anti_hardcoding_check([safe_test], base_dir=root), [])

            count_test = tests_dir / "test_bad_counts.py"
            count_test.write_text(_SYNTH_COUNT_SNIPPET, encoding="utf-8")
            count_hits = anti_hardcoding_check([count_test], base_dir=root)
            self.assertEqual(len(count_hits), 1, count_hits)
            self.assertIn("exact live-catalog count assertion", count_hits[0])

            bad_src = src_dir / "sample_mod.py"
            bad_src.write_text('sample_delta = 1\nMODEL = "glm-4.5-flash"\n', encoding="utf-8")
            src_hits = anti_hardcoding_check(
                [bad_src], patterns=[r"sample_delta\s*="], base_dir=root
            )
            self.assertEqual(len(src_hits), 2, src_hits)

    def test_github_workflow_defines_canary_local_overrides(self) -> None:
        wf = Path(".github/workflows/gates.yml").read_text(encoding="utf-8")
        self.assertIn("MPROVENAI_LOCAL_MODEL: canary-local-model", wf)
        self.assertIn("MPROVENAI_LOCAL_ENDPOINT: http://localhost:9999/v1", wf)


class QuietChecksFastModeTests(unittest.TestCase):
    """Verify --fast and -Fast execute gates, linters, and no-coverage targeted unittest."""

    def test_fast_mode_uses_no_coverage_targeted_unittest_and_default_keeps_coverage(self) -> None:
        seen_cmds: list[tuple[str, ...]] = []
        seen_test_envs: list[dict[str, str]] = []

        def fake_runner(
            argv: Sequence[str], _cwd: Path, env: Mapping[str, str]
        ) -> subprocess.CompletedProcess[str]:
            cmd = tuple(argv)
            seen_cmds.append(cmd)
            if cmd[:2] == ("git", "status"):
                return subprocess.CompletedProcess(
                    list(cmd), 0, " M tests/test_projection_and_validation.py\n", ""
                )
            if "unittest" in cmd:
                seen_test_envs.append(dict(env))
                return subprocess.CompletedProcess(list(cmd), 0, "", "Ran 5 tests in 0.05s\n\nOK\n")
            return subprocess.CompletedProcess(list(cmd), 0, "PASS g1\n", "")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = quiet_checks.main(["--fast"], runner=fake_runner)
        self.assertEqual(rc, 0)
        self.assertFalse(any("coverage" in cmd for cmd in seen_cmds))
        test_cmds = [cmd for cmd in seen_cmds if "unittest" in cmd]
        self.assertEqual(len(test_cmds), 1)
        self.assertIn("tests/test_projection_and_validation.py", test_cmds[0])
        self.assertIn("SUMMARY: 7/7 checks passed", buf.getvalue())

        default_specs = quiet_checks.build_check_specs("python")
        tests_spec = next(spec for spec in default_specs if spec.name == "tests")
        self.assertTrue(any("coverage" in cmd for cmd in tests_spec.commands))
        self.assertEqual(len(default_specs), 7)

        ps1_text = Path("scripts/run_quiet_checks.ps1").read_text(encoding="utf-8")
        self.assertIn("[switch]$Fast", ps1_text)
        self.assertIn("--fast", ps1_text)


class ProviderModelsDiscoveryCacheTests(unittest.TestCase):
    """Verify 24h TTL cloud /models discovery cache, diffing, redaction, and CLI wiring."""

    def test_24h_ttl_cache_dedups_providers_diffs_catalog_and_retired_and_refreshes(self) -> None:
        catalog = _synth_cloud_catalog()
        raw_secret = "".join(["nvapi-", "Z" * 28])
        resolver = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_ALPHA_KEY": raw_secret}.get
        )
        probe_calls: list[str] = []
        now_box = [1_700_000_000.0]

        def fake_probe(
            url: str, headers: Mapping[str, str], _timeout: int
        ) -> HttpTransportResponse:
            probe_calls.append(url)
            self.assertEqual(headers.get("Authorization"), f"Bearer {raw_secret}")
            body = json.dumps(
                {
                    "data": [
                        {"id": "alpha/existing-1"},
                        {"id": "models/alpha/existing-2"},
                        {"id": "alpha/retired-old"},
                        {"id": "alpha/brand-new-a"},
                        {"id": "alpha/brand-new-b"},
                    ]
                }
            )
            return HttpTransportResponse(200, body, {}, latency_ms=12)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            retired_path = root / "models_retired.json"
            retired_path.write_text(
                json.dumps(
                    {
                        "retired_models": [
                            {
                                "slot_id": "cloud_alpha_old",
                                "provider": "provider_alpha",
                                "upstream_model": "alpha/retired-old",
                                "retired_reason": "deprecated_or_unavailable",
                                "retired_at": "2026-12-20",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            cache_path = root / "ledger" / "provider_models_cache.json"

            # 1. Cold miss probes provider_alpha once (sibling deduped, paused beta skipped).
            first = discover_cloud_provider_models(
                catalog,
                secret_resolver=resolver,
                retired_models_path=retired_path,
                cache_path=cache_path,
                probe_transport=fake_probe,
                clock=lambda: now_box[0],
            )
            self.assertEqual(len(probe_calls), 1)
            self.assertEqual(first["providers_checked"], 1)
            self.assertEqual(first["probed_live"], 1)
            self.assertEqual(first["cache_hits"], 0)
            self.assertEqual(first["total_new_models"], 2)
            self.assertEqual(
                first["providers"][0]["sample_new_models"],
                ["alpha/brand-new-a", "alpha/brand-new-b"],
            )
            self.assertFalse(first["catalogs_mutated"])
            self.assertNotIn(raw_secret, cache_path.read_text(encoding="utf-8"))
            self.assertIn(
                "provider_alpha|https://alpha.example.invalid/v1",
                load_provider_models_cache(cache_path)["providers"],
            )

            # 2. Within 24h TTL uses cache with zero live probes.
            now_box[0] += 3600.0
            second = discover_cloud_provider_models(
                catalog,
                secret_resolver=resolver,
                retired_models_path=retired_path,
                cache_path=cache_path,
                probe_transport=fake_probe,
                clock=lambda: now_box[0],
            )
            self.assertEqual(len(probe_calls), 1)
            self.assertEqual(second["cache_hits"], 1)
            self.assertEqual(second["probed_live"], 0)
            self.assertEqual(second["total_new_models"], 2)

            # 3. --refresh-models forces a live re-probe inside TTL.
            third = discover_cloud_provider_models(
                catalog,
                secret_resolver=resolver,
                retired_models_path=retired_path,
                cache_path=cache_path,
                refresh=True,
                probe_transport=fake_probe,
                clock=lambda: now_box[0],
            )
            self.assertEqual(len(probe_calls), 2)
            self.assertEqual(third["probed_live"], 1)

            # 4. Past 24h TTL re-probes automatically.
            now_box[0] += 86_405.0
            fourth = discover_cloud_provider_models(
                catalog,
                secret_resolver=resolver,
                retired_models_path=retired_path,
                cache_path=cache_path,
                probe_transport=fake_probe,
                clock=lambda: now_box[0],
            )
            self.assertEqual(len(probe_calls), 3)
            self.assertEqual(fourth["probed_live"], 1)

            # 5. Cache path inside catalogs/ is blocked.
            with self.assertRaises(ValueError):
                discover_cloud_provider_models(
                    catalog,
                    secret_resolver=resolver,
                    retired_models_path=retired_path,
                    cache_path=root / "catalogs" / "bad_cache.json",
                    refresh=True,
                    probe_transport=fake_probe,
                    clock=lambda: now_box[0],
                )

            line = format_provider_discovery_line(fourth)
            assert line is not None
            self.assertIn("2 untested chat) across 1 provider(s)", line)
            self.assertIn("--show-discovered", line)
            self.assertEqual(negative_framing_detector(line), [])
            expanded = format_provider_discovery_line(fourth, show_discovered=True)
            assert expanded is not None
            self.assertIn("provider_alpha:", expanded)
            self.assertIn("alpha/brand-new-a, alpha/brand-new-b", expanded)

    def test_doctor_maintain_cli_and_roadmap_hygiene_integration(self) -> None:
        args_doc = build_unified_cli_parser().parse_args(["doctor", "--refresh-models"])
        self.assertIn("--refresh-models", doctor_argv(args_doc))
        args_maint = build_unified_cli_parser().parse_args(["maintain", "--refresh-models"])
        self.assertTrue(args_maint.refresh_models)

        catalog = _synth_cloud_catalog()
        resolver = EnvSecretResolver(
            env_getter={"MPROVENAI_SECRET_WORKSPACE_ALPHA_KEY": "synth-tok"}.get
        )
        sec_cat = {"adapters": [{"id": "local_env", "status": "active", "preference_rank": 1}]}

        def cloud_probe(_u: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            body = json.dumps({"data": [{"id": "alpha/existing-1"}, {"id": "alpha/fresh-x"}]})
            return HttpTransportResponse(200, body, {}, latency_ms=5)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "ledger" / "provider_models_cache.json"
            doc = run_runtime_doctor(
                catalog,
                secrets_catalog=sec_cat,
                onboarding_profiles={"profiles": []},
                secret_resolver=resolver,
                provider_cache_path=cache_path,
                cloud_probe_transport=cloud_probe,
                env_getter={}.get,
            )
            self.assertEqual(doc["provider_model_discovery"]["total_new_models"], 1)
            card = format_doctor_summary(doc)
            self.assertIn("Cloud discovery (24h cache):", card)
            self.assertIn("--show-discovered", card)
            self.assertIn("alpha/fresh-x", format_doctor_summary(doc, show_discovered=True))
            self.assertEqual(negative_framing_detector(card), [])

            cat_dir = root / "catalogs" / "models"
            cat_dir.mkdir(parents=True)
            (cat_dir / "01_test.json").write_text(json.dumps(catalog), encoding="utf-8")
            (root / "ledger").mkdir(exist_ok=True)
            maint = maintain_model_slots(
                ModelHealthRequest(
                    workspace_root=root,
                    apply=False,
                    probe=False,
                    provider_cache_path=cache_path,
                ),
                cloud_probe_transport=cloud_probe,
            )
            self.assertEqual(maint["provider_model_discovery"]["cache_hits"], 1)
            maint_card = format_model_health_summary(maint)
            self.assertIn("Cloud discovery (24h cache):", maint_card)
            self.assertEqual(negative_framing_detector(maint_card), [])

        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        by_done = {s["slice_id"]: s for s in completed["completed_slices"]}
        self.assertEqual(by_done["eval-promote-via-pr-boundary"]["merged_commit"], "3ae2be1")
        self.assertIn("routing-24h-endpoint-discovery-rotation", by_done)

        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        open_ids = {s["slice_id"] for s in roadmap["slices"]}
        self.assertNotIn("routing-24h-endpoint-discovery-rotation", open_ids)
        selected = select_next_roadmap_slice(Path("."))["selected_slice"]
        self.assertIn(selected["slice_id"], open_ids)
        self.assertIn(selected["priority_tier"], {"immediate", "near_term", "later"})


if __name__ == "__main__":
    unittest.main()
