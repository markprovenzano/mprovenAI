"""Targeted unit tests for model ingestion companion record synthesis and publishing."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.ingest import (
    PLANNED_SHARD_FILENAME,
    format_ingest_summary,
    ingest_candidate_batch,
    render_ingestion_contract,
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
    write_model_companions_atomically,
)
from adapters.triage_parts.publish import PublishHooks, publish_ready_batch
from adapters.triage_parts.publish_git import default_apply

from mprovenAI.harness.catalog_hygiene import (
    audit_catalog_hygiene,
    iter_catalog_source_files,
    load_catalog_payload,
    validate_catalog_normalization,
)
from mprovenAI.harness.code_checks import complexity_cap_check, module_boundary_check
from mprovenAI.harness.gates import negative_framing_detector
from mprovenAI.harness.validate import load_schema, validate_payload

_SYNTH_LOCAL_MODEL_ID = "mod-local-rtx-candidate-30b"
_SYNTH_LOCAL_UPSTREAM = "local-rtx-candidate:latest"


def _local_muse_glimmer_candidate(
    model_id: str = _SYNTH_LOCAL_MODEL_ID, **overrides: Any
) -> dict[str, Any]:
    """Build a schema-valid synthetic local RTX 5090 model candidate matching the Hopper format."""
    models_data, err = load_catalog_payload(Path("catalogs/models.json"))
    assert err is None and models_data is not None
    template = dict(models_data["models"][0])
    base: dict[str, Any] = {
        **template,
        "model_id": model_id,
        "upstream_model": _SYNTH_LOCAL_UPSTREAM,
        "fallback_chain": ["local_ollama_qwen3_8_27b"],
        "secret_ref": None,
        "status": "planned",
        "description": (
            "Synthetic local RTX 5090 Ollama slot serving local-rtx-candidate:latest "
            "for private structured drafting and companion synthesis verification."
        ),
    }
    return {**base, **overrides}


def _cloud_candidate(model_id: str = "cloud_partner_reasoner", **overrides: Any) -> dict[str, Any]:
    """Build a schema-valid planned cloud model candidate."""
    base = _local_muse_glimmer_candidate(
        model_id,
        provider="groq",
        adapter_type="openai_compatible",
        endpoint_url="https://api.groq.com/openai/v1",
        upstream_model="partner/reasoner-32b",
        api_path="/chat/completions",
        health_paths=["/models"],
        auth_header="Authorization",
        auth_scheme="Bearer",
        tier="reasoning",
        privacy_tier="cloud_zero_retention",
        reasoning_effort="high",
        cost_per_1m_input=0.5,
        cost_per_1m_output=1.5,
        latency_p95_ms=2200,
        rpm_limit=30,
        tpm_limit=100000,
        secret_ref="secret://local_env/workspace/groq_api_key",
        delegation_tier="complex_reasoning",
        capabilities=["extended_reasoning", "adversarial_critique", "json_schema_strict"],
        description="Planned cloud reasoning slot for adversarial mismatch checking.",
    )
    return {**base, **overrides}


def _copy_catalog_workspace(tmp_dir: str) -> Path:
    root = Path(tmp_dir)
    shutil.copytree(Path("catalogs"), root / "catalogs")
    return root


class TestIngestModelCompanions(unittest.TestCase):
    """Verify deterministic companion synthesis, dry-run safety, idempotency, and gate parity."""

    def test_dry_run_reports_planned_companions_without_mutating_catalogs(self) -> None:
        """Dry-run reports planned companion records while leaving all catalog files unchanged."""
        batch = {"models": [_local_muse_glimmer_candidate()]}
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = _copy_catalog_workspace(tmp_dir)
            cap_files = iter_catalog_source_files(root / "catalogs" / "model_capabilities.json")
            prof_files = iter_catalog_source_files(root / "catalogs" / "onboarding_profiles.json")
            planned_shard = root / "catalogs" / "models" / PLANNED_SHARD_FILENAME
            before_cap = {p: p.read_bytes() for p in cap_files}
            before_prof = {p: p.read_bytes() for p in prof_files}
            before_shard = planned_shard.read_bytes() if planned_shard.exists() else None

            report = ingest_candidate_batch(
                batch, workspace_root=root, source="manual", apply=False
            )
            self.assertEqual(report["status"], "validated", report)
            self.assertTrue(report["dry_run"])
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(report["written_files"], [])
            self.assertEqual(
                report["planned_companions"],
                {
                    "model_capabilities.json": [_SYNTH_LOCAL_MODEL_ID],
                    "onboarding_profiles.json": [f"models:{_SYNTH_LOCAL_MODEL_ID}"],
                },
            )
            self.assertEqual({p: p.read_bytes() for p in cap_files}, before_cap)
            self.assertEqual({p: p.read_bytes() for p in prof_files}, before_prof)
            after_shard = planned_shard.read_bytes() if planned_shard.exists() else None
            self.assertEqual(after_shard, before_shard)

            card = format_ingest_summary(report)
            self.assertIn("Planned companions:", card)
            self.assertIn(_SYNTH_LOCAL_MODEL_ID, card)
            self.assertEqual(negative_framing_detector(card), [])

    def test_apply_and_publish_local_model_creates_companions_and_passes_normalization(
        self,
    ) -> None:
        """Ingesting a local model fills extended defaults, writes companions, and normalizes."""
        candidate = _local_muse_glimmer_candidate()
        for field in ("capabilities", "quota_policy", "eval_priors", "allowed_harness_types"):
            candidate.pop(field, None)
        batch = {"models": [candidate]}
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = _copy_catalog_workspace(tmp_dir)
            report = ingest_candidate_batch(batch, workspace_root=root, source="manual", apply=True)
            self.assertEqual(report["status"], "applied", report)
            self.assertTrue(report["catalogs_mutated"])
            self.assertEqual(
                set(report["written_files"]),
                {
                    f"catalogs/models/{PLANNED_SHARD_FILENAME}",
                    "catalogs/model_capabilities/01_local_capabilities.json",
                    "catalogs/onboarding_profiles/03_local_model_profiles.json",
                },
            )

            cap_doc, c_err = load_catalog_payload(root / "catalogs/model_capabilities.json")
            prof_doc, p_err = load_catalog_payload(root / "catalogs/onboarding_profiles.json")
            self.assertIsNone(c_err)
            self.assertIsNone(p_err)
            assert cap_doc is not None and prof_doc is not None
            for doc, schema_rel in (
                (cap_doc, "catalogs/schemas/model_capabilities.json"),
                (prof_doc, "catalogs/schemas/onboarding_profiles.json"),
            ):
                self.assertEqual(validate_payload(doc, load_schema(root / schema_rel)), [])

            cap_entry = next(
                r for r in cap_doc["model_capabilities"] if r["model_id"] == _SYNTH_LOCAL_MODEL_ID
            )
            self.assertEqual(cap_entry["runtime_class"], "local_ollama")
            self.assertEqual(cap_entry["provider_family"], "ollama")
            self.assertEqual(cap_entry["cost_profile"], "zero_local")
            self.assertIn("drafter", cap_entry["workflow_roles"])

            prof_entry = next(
                r
                for r in prof_doc["profiles"]
                if r["entity_catalog"] == "models.json" and r["entity_id"] == _SYNTH_LOCAL_MODEL_ID
            )
            self.assertEqual(prof_entry["profile_id"], f"models:{_SYNTH_LOCAL_MODEL_ID}")
            self.assertEqual(prof_entry["deployment_mode"], "local_endpoint")
            self.assertFalse(prof_entry["requires_api_key"])
            self.assertEqual(prof_entry["default_upstream_model"], _SYNTH_LOCAL_UPSTREAM)
            self.assertIn("http://localhost:11434/v1", prof_entry["probe_endpoints"])

            models_after, m_err = load_catalog_payload(root / "catalogs/models.json")
            self.assertIsNone(m_err)
            assert models_after is not None
            staged = next(
                m for m in models_after["models"] if m["model_id"] == _SYNTH_LOCAL_MODEL_ID
            )
            for field in ("capabilities", "quota_policy", "eval_priors", "allowed_harness_types"):
                self.assertTrue(staged.get(field), field)

            self.assertEqual(validate_catalog_normalization(root), [])
            self.assertEqual(audit_catalog_hygiene(root)["errors"], [])
            self.assertIn(f"`{_SYNTH_LOCAL_MODEL_ID}`", render_ingestion_contract(root))

    def test_triage_publish_flow_unblocks_local_model_batch(self) -> None:
        """Idea Hopper publish applies a local model batch and passes normalization."""
        batch = {"models": [_local_muse_glimmer_candidate()]}
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = _copy_catalog_workspace(tmp_dir)
            ledger_path = root / "ledger" / "triage_ledger.json"
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            ledger_path.write_text(json.dumps({"items": {}}), encoding="utf-8")

            def _fake_cmd(argv: Any, _cwd: Path) -> tuple[int, str, str]:
                if argv[:2] == ("git", "status"):
                    return 0, "", ""
                if argv[:2] == ("git", "rev-parse"):
                    return 0, "main", ""
                if argv[:2] == ("gh", "pr"):
                    return 0, "https://github.com/markprovenzano/mprovenAI/pull/199\n", ""
                return 0, "", ""

            def _verify_norm(ws: Path) -> tuple[int, str]:
                errs = validate_catalog_normalization(ws)
                return (0, "PASS catalog_normalization_gate") if not errs else (1, "\n".join(errs))

            hooks = PublishHooks(
                run_command=_fake_cmd,
                apply_batch=default_apply,
                run_gates=_verify_norm,
                stamp_doc=lambda *_args: "",
                cleanup_doc=lambda *_args: "cleaned",
            )
            outcome = publish_ready_batch(
                publish=True,
                catalog={"staged": True, "checker_verdict": "approved", "batch": batch},
                rows=[{"bucket": "mprovenai_catalog", "title": "Muse Glimmer 1.5 30B"}],
                run_id="run-1",
                ledger_path=ledger_path,
                workspace=root,
                hooks=hooks,
                notice=lambda _msg: None,
                environ={},
            )
            self.assertEqual(outcome["publish_status"], "opened", outcome)
            self.assertEqual(validate_catalog_normalization(root), [])
            models_data, err = load_catalog_payload(root / "catalogs" / "models.json")
            self.assertIsNone(err)
            assert models_data is not None
            self.assertIn(_SYNTH_LOCAL_MODEL_ID, {m["model_id"] for m in models_data["models"]})

    def test_idempotency_and_partial_preexisting_companion_skip(self) -> None:
        """Repeated runs emit zero duplicate companions and skip pre-existing entries."""
        candidate = _local_muse_glimmer_candidate()
        batch = {"models": [candidate]}
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = _copy_catalog_workspace(tmp_dir)
            first = ingest_candidate_batch(batch, workspace_root=root, apply=True)
            self.assertEqual(first["status"], "applied")

            second = ingest_candidate_batch(batch, workspace_root=root, apply=True)
            self.assertEqual(second["status"], "blocked")
            self.assertFalse(second["catalogs_mutated"])

            direct_plan = {
                "model_capabilities.json": [synthesize_model_capability_record(candidate)],
                "onboarding_profiles.json": [synthesize_model_onboarding_profile(candidate)],
            }
            self.assertEqual(write_model_companions_atomically(root, direct_plan), [])

            cap_doc, c_err = load_catalog_payload(root / "catalogs" / "model_capabilities.json")
            prof_doc, p_err = load_catalog_payload(root / "catalogs" / "onboarding_profiles.json")
            self.assertIsNone(c_err)
            self.assertIsNone(p_err)
            assert cap_doc is not None and prof_doc is not None
            cap_matches = [
                row
                for row in cap_doc["model_capabilities"]
                if row["model_id"] == candidate["model_id"]
            ]
            prof_matches = [
                row
                for row in prof_doc["profiles"]
                if row["entity_catalog"] == "models.json"
                and row["entity_id"] == candidate["model_id"]
            ]
            self.assertEqual(len(cap_matches), 1)
            self.assertEqual(len(prof_matches), 1)

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = _copy_catalog_workspace(tmp_dir)
            cap_path = root / "catalogs" / "model_capabilities" / "01_local_capabilities.json"
            partial_cap_doc = json.loads(cap_path.read_text(encoding="utf-8"))
            partial_cap_doc["model_capabilities"].append(
                synthesize_model_capability_record(candidate)
            )
            cap_path.write_text(json.dumps(partial_cap_doc, indent=2) + "\n", encoding="utf-8")

            dry = ingest_candidate_batch(batch, workspace_root=root, apply=False)
            self.assertEqual(dry["status"], "validated")
            self.assertEqual(
                dry["planned_companions"],
                {"onboarding_profiles.json": [f"models:{_SYNTH_LOCAL_MODEL_ID}"]},
            )
            applied = ingest_candidate_batch(batch, workspace_root=root, apply=True)
            self.assertEqual(applied["status"], "applied")
            self.assertFalse(any("model_capabilities" in p for p in applied["written_files"]))
            self.assertIn(
                "catalogs/onboarding_profiles/03_local_model_profiles.json",
                applied["written_files"],
            )
            self.assertEqual(validate_catalog_normalization(root), [])

    def test_cloud_model_companion_synthesis_and_module_caps(self) -> None:
        """Cloud models synthesize cloud_direct/requires_api_key profiles under size caps."""
        cloud_entry = _cloud_candidate()
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = _copy_catalog_workspace(tmp_dir)
            report = ingest_candidate_batch(
                {"models": [cloud_entry]}, workspace_root=root, apply=True
            )
            self.assertEqual(report["status"], "applied", report)
            wf = report["written_files"]
            self.assertTrue(any(re.search(r"/\d{2}_cloud_capabilities\.json$", p) for p in wf), wf)
            self.assertTrue(
                any(re.search(r"/\d{2}_cloud_model_profiles\.json$", p) for p in wf), wf
            )
            self.assertEqual(validate_catalog_normalization(root), [])
            prof_doc, p_err = load_catalog_payload(root / "catalogs" / "onboarding_profiles.json")
            self.assertIsNone(p_err)
            assert prof_doc is not None
            prof = next(
                row
                for row in prof_doc["profiles"]
                if row["entity_catalog"] == "models.json"
                and row["entity_id"] == "cloud_partner_reasoner"
            )
            self.assertEqual(prof["deployment_mode"], "cloud_direct")
            self.assertTrue(prof["requires_api_key"])
            self.assertNotIn("probe_endpoints", prof)
            self.assertIsNone(prof["local_runtime_hint"])

        checked = [
            Path("adapters/ingest_parts/companions.py"),
            Path("adapters/ingest_parts/companion_shards.py"),
            Path("adapters/ingest_parts/companion_synth.py"),
            Path(__file__),
        ]
        for path in checked:
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 350, str(path))
        self.assertEqual(complexity_cap_check(checked, max_complexity=10), [])
        self.assertEqual(module_boundary_check(Path(".")), [])


if __name__ == "__main__":
    unittest.main()
