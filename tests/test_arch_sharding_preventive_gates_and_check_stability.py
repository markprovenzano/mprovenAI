"""Tests for companion sharding, cap-ratchet, anti-hardcoding, sprawl/doc budget, and checks."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.execution.modality import classify_model_modality
from adapters.ingest_parts.companion_shards import (
    atomic_write_compact_json,
    dump_compact_json,
)
from adapters.ingest_parts.companion_synth import (
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
)
from adapters.ingest_parts.companions import write_model_companions_atomically
from adapters.onboarding_parts.model_onboard_shards import stage_batch_candidates
from scripts import quiet_checks, quiet_checks_parallel

from mprovenAI.harness.catalog_hygiene import (
    audit_catalog_hygiene,
    iter_catalog_source_files,
    load_catalog_payload,
    validate_catalog_normalization,
)
from mprovenAI.harness.catalog_hygiene_checks.line_ratchet import catalog_line_cap_check
from mprovenAI.harness.code_checks import (
    anti_hardcoding_check,
    catalog_static_knob_ratchet_check,
    curation_cap_ratchet_check,
    package_sprawl_and_doc_budget_check,
)


def _copy_catalogs(dest: Path) -> None:
    shutil.copytree(Path("catalogs"), dest / "catalogs")


def _synth_model_entry(slot_id: str, *, is_local: bool, provider: str) -> dict[str, Any]:
    loaded, err = load_catalog_payload(Path("catalogs/models.json"))
    assert err is None and isinstance(loaded, Mapping)
    template = dict(loaded["models"][0])
    if is_local:
        return {
            **template,
            "model_id": slot_id,
            "provider": "local_gpu",
            "adapter_type": "ollama",
            "endpoint_url": "http://localhost:11434/v1",
            "upstream_model": f"{slot_id}:latest",
            "secret_ref": None,
            "privacy_tier": "local_only",
            "tier": "local",
            "status": "active",
            "description": f"Synthetic local graduated model {slot_id}.",
        }
    return {
        **template,
        "model_id": slot_id,
        "provider": provider,
        "adapter_type": "openai_compatible",
        "endpoint_url": "https://api.groq.com/openai/v1",
        "upstream_model": f"synth-org/{slot_id}",
        "secret_ref": "secret://local_env/workspace/groq_api_key",
        "privacy_tier": "cloud_zero_retention",
        "tier": "balanced",
        "status": "active",
        "description": f"Synthetic cloud graduated model {slot_id}.",
    }


class ShardedCompanionsAndCompactWriterTests(unittest.TestCase):
    """Verify domain-sharded companion writes, idempotency, and <500 line caps."""

    def test_three_plus_graduated_models_route_to_domain_shards_compactly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _copy_catalogs(ws)
            policy_shard = ws / "catalogs/onboarding_profiles/01_policy_and_patterns.json"
            secret_shard = ws / "catalogs/onboarding_profiles/02_secret_profiles.json"
            policy_before = policy_shard.read_bytes()
            secret_before = secret_shard.read_bytes()

            models_doc, _ = load_catalog_payload(ws / "catalogs/models.json")
            assert models_doc is not None
            existing = list(models_doc["models"])

            candidates = [
                {
                    "provider": "groq",
                    "upstream_model": "synth-grad/alpha-70b",
                    "canonical_lineage": "synth-grad-alpha-70b",
                    "sample_count": 6,
                    "pass_rate": 0.92,
                    "last_evaluated_at": "2026-12-27T00:00:00Z",
                },
                {
                    "provider": "groq",
                    "upstream_model": "synth-grad/beta-32b",
                    "canonical_lineage": "synth-grad-beta-32b",
                    "sample_count": 5,
                    "pass_rate": 0.9,
                    "last_evaluated_at": "2026-12-27T00:00:00Z",
                },
                {
                    "provider": "openrouter",
                    "upstream_model": "synth-grad/gamma-24b",
                    "canonical_lineage": "synth-grad-gamma-24b",
                    "sample_count": 5,
                    "pass_rate": 0.88,
                    "last_evaluated_at": "2026-12-27T00:00:00Z",
                },
                {
                    "provider": "local_gpu",
                    "upstream_model": "synth-local-delta:14b",
                    "canonical_lineage": "synth-local-delta-14b",
                    "sample_count": 4,
                    "pass_rate": 0.95,
                    "last_evaluated_at": "2026-12-27T00:00:00Z",
                },
            ]
            rows, staged_docs, errs = stage_batch_candidates(
                ws, candidates, existing_models=existing, secret_backend="local_env"
            )
            self.assertEqual(errs, [])
            self.assertEqual(len(rows), 4)
            for path, doc in staged_docs.items():
                atomic_write_compact_json(path, doc)

            self.assertEqual(policy_shard.read_bytes(), policy_before)
            self.assertEqual(secret_shard.read_bytes(), secret_before)
            self.assertEqual(validate_catalog_normalization(ws), [])
            self.assertEqual(catalog_line_cap_check(ws), [])
            self.assertEqual(audit_catalog_hygiene(ws)["oversized_catalogs"], [])

            for rel in ("model_capabilities.json", "onboarding_profiles.json"):
                for src in iter_catalog_source_files(ws / "catalogs" / rel):
                    lines = src.read_text(encoding="utf-8").splitlines()
                    self.assertLess(len(lines), 500, str(src))
                    # Idempotent rewrite preserves exact line count.
                    reparsed = json.loads("\n".join(lines))
                    self.assertEqual(len(dump_compact_json(reparsed).splitlines()), len(lines))

    def test_companion_writer_separates_local_and_cloud_shards_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _copy_catalogs(ws)
            local_m = _synth_model_entry("synth_local_a", is_local=True, provider="local_gpu")
            cloud_m = _synth_model_entry("synth_cloud_b", is_local=False, provider="groq")
            plan = {
                "model_capabilities.json": [
                    synthesize_model_capability_record(local_m),
                    synthesize_model_capability_record(cloud_m),
                ],
                "onboarding_profiles.json": [
                    synthesize_model_onboarding_profile(local_m),
                    synthesize_model_onboarding_profile(cloud_m),
                ],
            }
            written = write_model_companions_atomically(ws, plan)
            self.assertEqual(len(written), 4)
            expected_patterns = (
                r"catalogs/model_capabilities/\d{2}_local_capabilities\.json",
                r"catalogs/model_capabilities/\d{2}_cloud_capabilities\.json",
                r"catalogs/onboarding_profiles/\d{2}_local_model_profiles\.json",
                r"catalogs/onboarding_profiles/\d{2}_cloud_model_profiles\.json",
            )
            for pat in expected_patterns:
                self.assertTrue(
                    any(re.fullmatch(pat, rel) for rel in written),
                    f"expected companion shard matching {pat} in {written}",
                )
            self.assertEqual(write_model_companions_atomically(ws, plan), [])


class PreventiveGatesFailClosedTests(unittest.TestCase):
    """Negative tests verifying cap-ratchet, policy-cap, anti-hardcoding, and sprawl/doc gates."""

    def test_curation_cap_ratchet_gate_passes_live_and_blocks_inflations(self) -> None:
        self.assertEqual(curation_cap_ratchet_check(Path(".")), [])
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _copy_catalogs(ws)
            meta_p = ws / "catalogs/meta.json"
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            meta["grandfathered_catalog_line_caps"] = {"onboarding_profiles.json": 650}
            for entry in meta["catalog_registry"]:
                if entry["catalog_file"] == "onboarding_profiles.json":
                    entry["curation_policy"]["max_recommended_lines"] = 650
                if entry["catalog_file"] == "roadmap_completed.json":
                    entry["curation_policy"]["max_recommended_lines"] = 850
            meta_p.write_text(json.dumps(meta, indent=2), encoding="utf-8")

            sec_p = ws / "catalogs/gates/02_security_and_boundaries.json"
            sec = json.loads(sec_p.read_text(encoding="utf-8"))
            for gate in sec["gates"]:
                if gate["check_id"] == "complexity_cap":
                    gate["max_file_lines"] = 1050
                    gate["grandfathered_line_caps"] = {"adapters/foo.py": 1050}
                if gate["check_id"] == "uncataloged_policy_cap_gate":
                    gate["static_knob_ratchet_policy"]["grandfathered_baseline_count"] = 55
            sec_p.write_text(json.dumps(sec, indent=2), encoding="utf-8")

            hits = " | ".join(curation_cap_ratchet_check(ws))
            self.assertIn("onboarding_profiles.json", hits)
            self.assertIn("roadmap_completed.json", hits)
            self.assertIn("grandfathered_catalog_line_caps", hits)
            self.assertIn("max_file_lines", hits)
            self.assertIn("grandfathered_line_caps", hits)
            self.assertIn("grandfathered_baseline_count", hits)

    def test_policy_cap_gate_blocks_new_knobs_in_extended_catalog_scopes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _copy_catalogs(ws)
            for rel, inject in (
                ("catalogs/harnesses.json", ("synth_cooldown_seconds", 45)),
                ("catalogs/loop_topologies.json", ("synth_retry_threshold", 9)),
                ("catalogs/onboarding_profiles/01_policy_and_patterns.json", ("synth_cap", 12)),
            ):
                p = ws / rel
                doc = json.loads(p.read_text(encoding="utf-8"))
                doc[inject[0]] = inject[1]
                p.write_text(json.dumps(doc, indent=2), encoding="utf-8")
            targets = [
                ws / "catalogs/harnesses.json",
                ws / "catalogs/loop_topologies.json",
                ws / "catalogs/onboarding_profiles/01_policy_and_patterns.json",
            ]
            hits = " | ".join(catalog_static_knob_ratchet_check(targets, base_dir=ws))
            self.assertIn("synth_cooldown_seconds", hits)
            self.assertIn("synth_retry_threshold", hits)
            self.assertIn("synth_cap", hits)

    def test_anti_hardcoding_flags_adapter_brand_literals_while_catalog_modality_works(
        self,
    ) -> None:
        self.assertEqual(
            classify_model_modality("synth/nano-banana-v1", catalogs_dir=Path("catalogs")),
            "image_video",
        )
        self.assertEqual(
            classify_model_modality("synth/orpheus-v1", catalogs_dir=Path("catalogs")),
            "audio_tts",
        )
        self.assertEqual(
            classify_model_modality("synth/riva-translate-v1", catalogs_dir=Path("catalogs")),
            "translation",
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            mod = ws / "adapters/synth_parts/bad_brands.py"
            mod.parent.mkdir(parents=True, exist_ok=True)
            mod.write_text(
                'BRAND_MAP = {"nano-banana": "image_video", "orpheus": "audio_tts"}\n',
                encoding="utf-8",
            )
            hits = " | ".join(anti_hardcoding_check([mod], base_dir=ws))
            self.assertIn("nano-banana", hits)
            self.assertIn("orpheus", hits)

    def test_package_sprawl_and_doc_budget_gate_passes_live_and_blocks_violations(self) -> None:
        self.assertEqual(package_sprawl_and_doc_budget_check(Path(".")), [])
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            pkg = ws / "adapters/synth_new_pkg"
            pkg.mkdir(parents=True, exist_ok=True)
            for idx in range(25):
                (pkg / f"mod_{idx:02d}.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "docs").mkdir(parents=True, exist_ok=True)
            (ws / "docs/architecture.md").write_text("Short ok paragraph.\n", encoding="utf-8")
            (ws / "HANDOFF.md").write_text("ok\n", encoding="utf-8")
            policy = {
                "package_roots": ["src", "adapters"],
                "max_modules_per_package": 25,
                "grandfathered_package_module_caps": {},
                "doc_budget_targets": ["docs/architecture.md", "HANDOFF.md"],
                "max_doc_paragraph_chars": 1800,
            }
            self.assertEqual(package_sprawl_and_doc_budget_check(ws, policy=policy), [])

            # 26 modules in a synthetic package fails closed against 25, and doc budget fires
            (pkg / "mod_25.py").write_text("X = 1\n", encoding="utf-8")
            (ws / "docs/architecture.md").write_text("A" * 1850 + "\n", encoding="utf-8")
            hits = " | ".join(package_sprawl_and_doc_budget_check(ws, policy=policy))
            self.assertIn("adapters/synth_new_pkg", hits)
            self.assertIn("26 modules exceeds cap 25", hits)
            self.assertIn("docs/architecture.md:1", hits)

            # Raising max_modules_per_package to 26 fails closed against locked ceiling 25
            inflated = {**policy, "max_modules_per_package": 26}
            ceiling_hits = " | ".join(package_sprawl_and_doc_budget_check(ws, policy=inflated))
            self.assertIn("max_modules_per_package (26) exceeds locked ceiling 25", ceiling_hits)


class ParallelQuietChecksTimeoutAndProgressTests(unittest.TestCase):
    """Verify per-shard timeout diagnostics, live progress streaming, and PS1 flags."""

    def test_parallel_shard_timeout_reports_exact_modules_and_streams_progress(self) -> None:
        def _fake_runner(
            argv: Sequence[str],
            _cwd: Path,
            _env: Mapping[str, str],
            *,
            timeout: float | None = None,
        ) -> subprocess.CompletedProcess[str]:
            if "tests/test_synth_stuck.py" in argv:
                raise subprocess.TimeoutExpired(list(argv), timeout or 5.0, "", "hung worker")
            return subprocess.CompletedProcess(list(argv), 0, "", "Ran 3 tests in 0.05s\n\nOK\n")

        stream = io.StringIO()
        proc = quiet_checks_parallel.run_parallel_coverage_tests(
            python_exe="python",
            repo_root=Path("."),
            env={},
            fail_under=80,
            workers=2,
            runner=_fake_runner,  # type: ignore[arg-type]
            modules=["tests/test_synth_fast.py", "tests/test_synth_stuck.py"],
            shard_timeout_seconds=12.0,
            emit_progress=True,
            progress_stream=stream,
        )
        self.assertEqual(proc.returncode, quiet_checks_parallel.SHARD_TIMEOUT_EXIT_CODE)
        self.assertIn("TIMEOUT shard 2/2 after 12s", proc.stderr)
        self.assertIn("tests/test_synth_stuck.py", proc.stderr)
        progress = stream.getvalue()
        self.assertIn("[shard 1/2] PASS", progress)
        self.assertIn("[shard 2/2] TIMEOUT", progress)
        self.assertIn("tests/test_synth_stuck.py", progress)

    def test_cli_shard_timeout_flag_and_ps1_parameters(self) -> None:
        args = quiet_checks.build_arg_parser().parse_args(
            ["--serial", "--workers", "2", "--shard-timeout", "180"]
        )
        self.assertTrue(args.serial)
        self.assertEqual(args.workers, 2)
        self.assertEqual(args.shard_timeout, 180)
        ps1_text = Path("scripts/run_quiet_checks.ps1").read_text(encoding="utf-8")
        for flag in ("$Serial", "$Workers", "$ShardTimeout", "--shard-timeout"):
            self.assertIn(flag, ps1_text)


if __name__ == "__main__":
    unittest.main()
