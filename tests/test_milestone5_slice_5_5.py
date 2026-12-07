"""Unit tests for Milestone 5 Slice 5.5: skills cleanup, adapters boundary, redaction, readiness."""

from __future__ import annotations

import json
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters import (
    REDACTED_SECRET_PLACEHOLDER,
    SECRET_REF_SCHEME,
    ModelAdapter,
    ModelInvocationRequest,
    ModelInvocationResponse,
    SecretResolver,
    SecretValue,
    TelemetryExporter,
    TelemetryExportResult,
    build_model_request_from_catalog,
    build_roadblock_callback,
    build_step_handler_from_adapter,
    build_telemetry_callback,
    is_valid_secret_ref,
    parse_secret_ref,
)

from mprovenAI.harness.code_checks import (
    ADRS_CATALOG_PATH,
    check_model_slot_readiness,
    evaluate_adr_revisit_triggers,
    extract_adr_status,
    find_fallback_chain_issues,
    load_adrs_catalog,
    model_activation_check,
    module_boundary_check,
    scan_text_for_pii,
    scan_text_for_secrets,
    validate_adr_file,
    validate_adrs_catalog_sync,
    validate_secret_ref,
)
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.harness import load_state, run_step
from mprovenAI.harness.run_gates import check_skill_contracts, runtime_secret_redaction_check
from mprovenAI.harness.runtime_policy import (
    RL_TRAJECTORY_SCHEMA_PATH,
    load_telemetry_catalog,
    redact_payload_values,
    redact_pii_text,
    redact_sensitive_text,
    resolve_telemetry_redact_pii,
    scan_payload_sensitive_data,
    verify_telemetry_redaction,
)
from mprovenAI.harness.skills import (
    SKILLS_CATALOG_PATH,
    core_skill_names,
    find_uncataloged_skill_files,
    load_skill_summary,
    resolve_skill_path,
    resolve_step_skills,
    validate_inline_skill_entry,
)
from mprovenAI.harness.validate import build_step_decision, load_schema, validate_payload


class _MockSecretResolver:
    """In-memory SecretResolver mock verifying edge-only credential resolution."""

    def __init__(
        self,
        adapter_id: str,
        secrets: Mapping[str, str],
        *,
        allowed_environments: set[str] | None = None,
    ) -> None:
        self._adapter_id = adapter_id
        self._secrets = dict(secrets)
        self._allowed = set(allowed_environments or {"local"})
        self.resolved_refs: list[str] = []

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        return environment in self._allowed

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        parsed = parse_secret_ref(secret_ref)
        if parsed.adapter_id != self._adapter_id:
            raise ValueError(f"mismatched secret adapter: {parsed.adapter_id}")
        if not self.supports_environment(environment):
            raise PermissionError(f"environment {environment!r} unsupported")
        raw = self._secrets[secret_ref]
        self.resolved_refs.append(secret_ref)
        return SecretValue(raw, ref=secret_ref)


class _MockModelAdapter:
    """Deterministic ModelAdapter mock exercising SecretResolver strictly at the edge."""

    def __init__(self, adapter_type: str = "litellm", *, echo_secret: bool = False) -> None:
        self._adapter_type = adapter_type
        self._echo_secret = echo_secret
        self.seen_requests: list[ModelInvocationRequest] = []
        self.revealed_credential_length: int = 0

    @property
    def adapter_type(self) -> str:
        return self._adapter_type

    def check_readiness(
        self,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
        environment: str = "local",
    ) -> list[str]:
        issues: list[str] = []
        if model_entry.get("adapter_type") != self._adapter_type:
            issues.append("adapter_type mismatch")
        secret_ref = model_entry.get("secret_ref")
        if isinstance(secret_ref, str):
            if secret_resolver is None:
                issues.append("missing secret_resolver")
            elif not secret_resolver.supports_environment(environment):
                issues.append("resolver does not support environment")
        return issues

    def invoke(
        self,
        request: ModelInvocationRequest,
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> ModelInvocationResponse:
        self.seen_requests.append(request)
        revealed = ""
        if request.secret_ref is not None and secret_resolver is not None:
            secret_val = secret_resolver.resolve(
                request.secret_ref, environment=request.environment
            )
            self.revealed_credential_length = len(secret_val.reveal())
            revealed = secret_val.reveal()
        summary = (
            f"Outcome: leaked {revealed}."
            if self._echo_secret and revealed
            else f"Outcome: completed {request.model_id} deterministically."
        )
        return ModelInvocationResponse(
            model_id=request.model_id,
            delta=build_step_decision(
                phase_delta="INIT_COMPLETE",
                handoff_summary=summary,
            ),
            input_tokens=64,
            output_tokens=32,
            latency_ms=15,
            estimated_cost_usd=0.0,
            raw_text_redacted="ok",
        )


class _MockTelemetryExporter:
    """In-memory TelemetryExporter capturing redacted trajectory and roadblock exports."""

    def __init__(self) -> None:
        self.trajectories: list[dict[str, Any]] = []
        self.roadblocks: list[dict[str, Any]] = []

    @property
    def adapter_type(self) -> str:
        return "stdout_json"

    def export_trajectory(
        self,
        record: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> TelemetryExportResult:
        _ = secret_resolver
        self.trajectories.append(dict(record))
        return TelemetryExportResult(
            telemetry_id="local_stdout_minimal",
            exported=True,
            redacted=not bool(verify_telemetry_redaction(record)),
            destination="stdout",
        )

    def export_roadblock(
        self,
        record: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> TelemetryExportResult:
        _ = secret_resolver
        self.roadblocks.append(dict(record))
        return TelemetryExportResult(
            telemetry_id="local_stdout_minimal",
            exported=True,
            redacted=not bool(verify_telemetry_redaction(record)),
            destination="stdout",
        )


class TestSkillsSingleSourceOfTruthCleanup(unittest.TestCase):
    """Verify skills/core/ removal, narrow core skills, and scoped governance skills."""

    def test_skills_core_directory_retired_and_narrow_core_skills_live_in_catalog(self) -> None:
        """skills/core/ is absent, 4 narrow core skills stay active, and governance skills scope."""
        self.assertFalse(Path("skills/core").exists())
        self.assertEqual(find_uncataloged_skill_files(), [])
        self.assertFalse(check_skill_contracts())

        narrow_core = core_skill_names(SKILLS_CATALOG_PATH)
        self.assertEqual(
            narrow_core,
            (
                "compact-handoff",
                "one-primary-output",
                "positive-framing",
                "scope-to-projected-slice",
            ),
        )
        # Governance and review skills activate selectively by step and harness profile.
        self.assertEqual(resolve_step_skills("init", harness_id="prod"), ("init-microstep",))
        self.assertIn("glossary-compliance", resolve_step_skills("docs", harness_id="dev"))
        self.assertIn("source-of-truth-alignment", resolve_step_skills("docs", harness_id="dev"))
        self.assertEqual(resolve_step_skills("docs", harness_id="prod"), ())
        self.assertIn(
            "surface-disagreement",
            resolve_step_skills("adversarial_review", harness_id="council_review"),
        )
        self.assertEqual(resolve_step_skills("adversarial_review", harness_id="prod"), ())

        # Inline skills load summaries without disk files while resolve_skill_path rejects inline.
        summary = load_skill_summary("compact-handoff")
        self.assertTrue(summary.startswith("compact-handoff:"))
        self.assertIn("Exit:", summary)
        with self.assertRaises(FileNotFoundError):
            resolve_skill_path("compact-handoff")

        # AGENTS.md references catalogs/skills.json directly without skills/core/ links.
        agents_text = Path("AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("catalogs/skills.json", agents_text)
        self.assertNotIn("skills/core/compact-handoff.md", agents_text)

    def test_uncataloged_skill_file_and_invalid_inline_skill_are_flagged(self) -> None:
        """Orphaned markdown files under skills/ and unsafe inline skills fail deterministically."""
        bad_inline: dict[str, Any] = {
            "skill_id": "bad-inline",
            "description": "Unsafe inline skill.",
            "file_path": None,
            "is_core": True,
            "purpose": "",
            "context_requirements": [],
            "exit_condition": "Do not emit history.",
        }
        errors = validate_inline_skill_entry(bad_inline)
        self.assertTrue(any("purpose" in err for err in errors))
        self.assertTrue(any("context_requirements" in err for err in errors))
        self.assertTrue(any("negative framing" in err for err in errors))

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "skills").mkdir()
            (root / "skills" / "orphan.md").write_text("# Orphan\n", encoding="utf-8")
            catalog = root / "skills.json"
            catalog.write_text(
                json.dumps(
                    {
                        "skills": [
                            {
                                "skill_id": "core-one",
                                "description": "Core rule.",
                                "file_path": None,
                                "is_core": True,
                                "purpose": "Keep step bounded.",
                                "context_requirements": ["Use projected slice."],
                                "exit_condition": "Emit valid output.",
                                "status": "active",
                            },
                            {
                                "skill_id": "step-one",
                                "description": "Step rule.",
                                "file_path": None,
                                "is_core": False,
                                "purpose": "Execute step cleanly.",
                                "context_requirements": ["Read slice."],
                                "exit_condition": "Return delta.",
                                "steps": ["init"],
                                "status": "active",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                find_uncataloged_skill_files(catalog_path=catalog, base_dir=root),
                ["skills/orphan.md"],
            )
            self.assertTrue(check_skill_contracts(catalog_path=catalog, base_dir=root))


class TestCandidateADR0003AndAdapterBoundary(unittest.TestCase):
    """Verify candidate ADR 0003, isolated adapters/ protocols, and secret:// isolation."""

    def test_candidate_adr_0003_validates_and_stays_proposed(self) -> None:
        """ADR 0003 passes ADR checks, positive framing, and stays Proposed for human review."""
        adr_path = Path("docs/adr/0003-adapters-boundary-and-secret-resolution.md")
        self.assertTrue(adr_path.is_file())
        self.assertEqual(validate_adr_file(adr_path), [])
        text = adr_path.read_text(encoding="utf-8")
        self.assertIn("- Status: Proposed", text)
        self.assertEqual(negative_framing_detector(text), [])
        self.assertEqual(stateful_drift_detector(text), [])

    def test_adrs_catalog_tracks_deferred_adrs_and_evaluates_revisit_triggers(self) -> None:
        """catalogs/adrs.json tracks catalog-backed ADRs 0001-0003 and evaluates triggers."""
        schema_path = Path("catalogs/schemas/adrs.json")
        catalog_text = ADRS_CATALOG_PATH.read_text(encoding="utf-8")
        schema_text = schema_path.read_text(encoding="utf-8")
        self.assertEqual(negative_framing_detector(catalog_text), [])
        self.assertEqual(stateful_drift_detector(catalog_text), [])
        self.assertEqual(negative_framing_detector(schema_text), [])
        self.assertEqual(stateful_drift_detector(schema_text), [])

        adrs_data = json.loads(catalog_text)
        self.assertEqual(validate_payload(adrs_data, load_schema(schema_path)), [])
        self.assertEqual(validate_adrs_catalog_sync(Path(".")), [])

        entries, load_errors = load_adrs_catalog(ADRS_CATALOG_PATH)
        self.assertEqual(load_errors, [])
        self.assertEqual([entry["adr_id"] for entry in entries], ["0001", "0002", "0003"])
        for entry in entries:
            self.assertEqual(entry["document_status"], "proposed")
            self.assertEqual(entry["review_disposition"], "catalog_backed")
            self.assertEqual(extract_adr_status(Path(entry["file_path"])), "proposed")
            self.assertTrue(entry["option_catalogs"])
            self.assertTrue(entry["revisit_triggers"])

        # Slice 5.8 is completed in catalogs/roadmap_completed.json, surfacing ADRs 0001-0003.
        due_live = evaluate_adr_revisit_triggers(Path("."))
        self.assertEqual([item["adr_id"] for item in due_live], ["0001", "0002", "0003"])

        # Isolated pre-5.8 roadmap evaluates zero baseline triggers, then metric and event triggers.
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            pre_5_8_roadmap = root / "pre_5_8_roadmap.json"
            pre_5_8_roadmap.write_text(
                json.dumps({"slices": [{"slice_id": "5.8", "status": "in_progress"}]}),
                encoding="utf-8",
            )
            self.assertEqual(
                evaluate_adr_revisit_triggers(Path("."), roadmap_catalog_path=pre_5_8_roadmap),
                [],
            )

            due_metric = evaluate_adr_revisit_triggers(
                Path("."),
                roadmap_catalog_path=pre_5_8_roadmap,
                metrics={"live_microstep_runs": 25},
            )
            self.assertEqual([item["adr_id"] for item in due_metric], ["0001"])
            self.assertIn("adr0001_live_microstep_volume", due_metric[0]["matched_triggers"])

            due_event = evaluate_adr_revisit_triggers(
                Path("."),
                roadmap_catalog_path=pre_5_8_roadmap,
                events=["external_secret_adapter_activated"],
            )
            self.assertEqual([item["adr_id"] for item in due_event], ["0003"])
            self.assertIn(
                "adr0003_live_secret_adapter_activation", due_event[0]["matched_triggers"]
            )

            fake_roadmap = root / "roadmap.json"
            fake_roadmap.write_text(
                json.dumps({"slices": [{"slice_id": "5.8", "status": "completed"}]}),
                encoding="utf-8",
            )
            due_slice = evaluate_adr_revisit_triggers(
                Path("."),
                roadmap_catalog_path=fake_roadmap,
            )
            self.assertEqual([item["adr_id"] for item in due_slice], ["0001", "0002", "0003"])

            # Untracked ADR files, status drift, and deferred ADRs missing triggers are flagged.
            adr_dir = root / "docs" / "adr"
            adr_dir.mkdir(parents=True)
            (adr_dir / "0001-demo.md").write_text(
                "# ADR 0001\n\n- Status: Proposed\n",
                encoding="utf-8",
            )
            (adr_dir / "0002-untracked.md").write_text(
                "# ADR 0002\n\n- Status: Proposed\n",
                encoding="utf-8",
            )
            bad_catalog = root / "adrs.json"
            bad_catalog.write_text(
                json.dumps(
                    {
                        "adrs": [
                            {
                                "adr_id": "0001",
                                "title": "Demo",
                                "file_path": "docs/adr/0001-demo.md",
                                "document_status": "accepted",
                                "review_disposition": "deferred",
                                "deferral_rationale": None,
                                "revisit_triggers": [],
                                "revisit_owner_role": "developer",
                                "schema_maturity": "provisional",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            sync_errs = validate_adrs_catalog_sync(root, adrs_catalog_path=bad_catalog)
            joined = " | ".join(sync_errs)
            self.assertIn("differs from disk status", joined)
            self.assertIn("deferral_rationale", joined)
            self.assertIn("revisit trigger", joined)
            self.assertIn("0002-untracked.md", joined)

    def test_secret_ref_parsing_and_redacting_secret_value(self) -> None:
        """parse_secret_ref validates secret:// URIs and SecretValue redacts str/repr."""
        parsed = parse_secret_ref("secret://openbao/workspace/litellm_api_key")
        self.assertEqual(parsed.adapter_id, "openbao")
        self.assertEqual(parsed.scope, "workspace")
        self.assertEqual(parsed.key_name, "litellm_api_key")
        self.assertTrue(parsed.raw_ref.startswith(SECRET_REF_SCHEME))
        self.assertTrue(is_valid_secret_ref(parsed.raw_ref))

        for bad_ref in (
            "https://example.com/secret",
            "secret://openbao/../escape/key",
            "secret://openbao/only_two",
            " secret://openbao/ws/key ",
            123,
        ):
            self.assertFalse(is_valid_secret_ref(bad_ref), repr(bad_ref))
            _adapter, err = validate_secret_ref(bad_ref)
            self.assertIsNotNone(err, repr(bad_ref))

        synthetic_secret = "".join(["sk-proj-", "Z" * 24])
        wrapped = SecretValue(synthetic_secret, ref=parsed.raw_ref)
        self.assertEqual(str(wrapped), REDACTED_SECRET_PLACEHOLDER)
        self.assertNotIn(synthetic_secret, repr(wrapped))
        self.assertIn(REDACTED_SECRET_PLACEHOLDER, repr(wrapped))
        self.assertEqual(wrapped.ref, parsed.raw_ref)
        self.assertEqual(wrapped.reveal(), synthetic_secret)
        with self.assertRaises(ValueError):
            SecretValue("", ref=parsed.raw_ref)

    def test_mock_adapter_and_exporter_isolate_secrets_from_ledger_prompts_and_telemetry(
        self,
    ) -> None:
        """Composed adapter runs end-to-end keeping raw secrets out of Ledger and telemetry."""
        synthetic_secret = "".join(["sk-proj-", "Q" * 24])
        secret_ref = "secret://openbao/workspace/litellm_api_key"
        resolver = _MockSecretResolver("openbao", {secret_ref: synthetic_secret})
        adapter = _MockModelAdapter("litellm")
        exporter = _MockTelemetryExporter()

        self.assertIsInstance(resolver, SecretResolver)
        self.assertIsInstance(adapter, ModelAdapter)
        self.assertIsInstance(exporter, TelemetryExporter)

        models_data = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))
        routed_slot = next(
            entry
            for entry in models_data["models"]
            if entry["model_id"] == "coordination_routed_default"
        )
        self.assertEqual(adapter.check_readiness(routed_slot, secret_resolver=resolver), [])
        self.assertTrue(adapter.check_readiness(routed_slot, secret_resolver=None))

        req = build_model_request_from_catalog(routed_slot, {"phase": "INIT"})
        self.assertEqual(req.secret_ref, secret_ref)

        responses: list[ModelInvocationResponse] = []
        exports: list[TelemetryExportResult] = []
        handler = build_step_handler_from_adapter(
            adapter,
            routed_slot,
            secret_resolver=resolver,
            on_response=responses.append,
        )
        tel_cb = build_telemetry_callback(
            exporter,
            secret_resolver=resolver,
            on_export=exports.append,
        )
        rb_cb = build_roadblock_callback(
            exporter, secret_resolver=resolver, on_export=exports.append
        )

        traj_schema = load_schema(RL_TRAJECTORY_SCHEMA_PATH)
        with tempfile.TemporaryDirectory() as tmp_dir:
            ledger_path = Path(tmp_dir) / "current.json"
            result = run_step(
                ledger_path=ledger_path,
                skill_names=(),
                handler=handler,
                telemetry_callback=tel_cb,
                roadblock_callback=rb_cb,
            )
            self.assertEqual(result["status"], "committed")
            self.assertEqual(len(responses), 1)
            self.assertEqual(adapter.revealed_credential_length, len(synthetic_secret))
            self.assertEqual(resolver.resolved_refs, [secret_ref])

            ledger_text = ledger_path.read_text(encoding="utf-8")
            self.assertNotIn(synthetic_secret, ledger_text)
            self.assertEqual(scan_text_for_secrets(ledger_text), [])
            self.assertEqual(len(exporter.trajectories), 1)
            self.assertEqual(validate_payload(exporter.trajectories[0], traj_schema), [])
            self.assertEqual(verify_telemetry_redaction(exporter.trajectories[0]), [])
            self.assertTrue(all(item.exported and item.redacted for item in exports))

            # If a faulty adapter echoes the raw secret in its delta, post_call_gates blocks commit.
            leaking_adapter = _MockModelAdapter("litellm", echo_secret=True)
            leaking_handler = build_step_handler_from_adapter(
                leaking_adapter,
                routed_slot,
                secret_resolver=resolver,
            )
            blocked_ledger = Path(tmp_dir) / "blocked.json"
            blocked = run_step(
                ledger_path=blocked_ledger,
                skill_names=(),
                handler=leaking_handler,
                telemetry_callback=tel_cb,
                roadblock_callback=rb_cb,
            )
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("unredacted secret", blocked["reason"])
            self.assertIn("secret_leak_detected", blocked["failure_ids"])
            self.assertFalse(blocked_ledger.exists())
            self.assertTrue(exporter.roadblocks)
            self.assertNotIn(synthetic_secret, json.dumps(exporter.roadblocks))
            self.assertNotIn(synthetic_secret, json.dumps(exporter.trajectories))

    def test_module_boundary_check_blocks_core_adapter_imports_and_adapter_projection_imports(
        self,
    ) -> None:
        """Core modules keep zero adapter imports and adapters keep zero projection imports."""
        self.assertEqual(module_boundary_check(Path(".")), [])
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "adapters").mkdir()
            (root / "adapters" / "bad_adapter.py").write_text(
                "from mprovenAI.projection import project\n",
                encoding="utf-8",
            )
            violations = module_boundary_check(root)
            self.assertTrue(any("bad_adapter.py" in item for item in violations))


class TestRuntimeRedactionAndModelActivationGates(unittest.TestCase):
    """Verify runtime_secret_redaction_gate and model_activation_gate enforcement."""

    def test_runtime_secret_and_pii_redaction_blocks_pre_call_and_post_call_leaks(self) -> None:
        """Unredacted secrets or PII block pre_call and post_call and stay redacted in telemetry."""
        synthetic_key = "".join(["xai-", "B" * 24])
        synthetic_email = "alice.tester" + "@" + "example.org"
        synthetic_ssn = "123-45-6789"
        synthetic_phone = "(555) 234-5678"

        self.assertIn("email_address", scan_text_for_pii(synthetic_email))
        self.assertIn("us_ssn", scan_text_for_pii(synthetic_ssn))
        self.assertIn("us_phone_number", scan_text_for_pii(synthetic_phone))
        self.assertEqual(scan_text_for_pii("2026-12-06T12:00:00Z rb-abcdef123456"), [])

        redacted = redact_pii_text(f"{synthetic_email} {synthetic_ssn} {synthetic_phone}")
        self.assertNotIn(synthetic_email, redacted)
        self.assertNotIn(synthetic_ssn, redacted)
        self.assertNotIn(synthetic_phone, redacted)

        nested = redact_payload_values({"a": [f"key={synthetic_key}", f"mail={synthetic_email}"]})
        self.assertEqual(scan_payload_sensitive_data(nested), [])
        self.assertEqual(
            redact_sensitive_text(f"k={synthetic_key}", redact_pii=False), "k=[REDACTED]"
        )
        self.assertTrue(runtime_secret_redaction_check({"msg": synthetic_email}))
        self.assertFalse(runtime_secret_redaction_check({"msg": "clean status"}))

        telemetry_catalog, tel_errors = load_telemetry_catalog()
        self.assertEqual(tel_errors, [])
        self.assertTrue(
            resolve_telemetry_redact_pii(
                {"default_telemetry_id": "local_stdout_minimal"}, telemetry_catalog
            )
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            # 1. Pre-call blocks unredacted secret in step_name before handler runs.
            pre_secret = run_step(
                step_name=f"deploy {synthetic_key}",
                ledger_path=root / "l1.json",
                skill_names=(),
            )
            self.assertEqual(pre_secret["status"], "blocked")
            self.assertIn("secret_leak_detected", pre_secret["failure_ids"])
            self.assertFalse((root / "l1.json").exists())
            self.assertNotIn(synthetic_key, json.dumps(pre_secret["telemetry_events"]))

            # 2. Pre-call blocks unredacted PII in step_name via runtime_secret_redaction_gate.
            pre_pii = run_step(
                step_name=f"notify {synthetic_email}",
                ledger_path=root / "l2.json",
                skill_names=(),
            )
            self.assertEqual(pre_pii["status"], "blocked")
            self.assertIn("pii_leak_detected", pre_pii["failure_ids"])
            self.assertFalse((root / "l2.json").exists())
            self.assertNotIn(synthetic_email, json.dumps(pre_pii["telemetry_events"]))

            # 3. Post-call blocks unredacted PII in delta handoff_summary, preserving Ledger.
            post_pii = run_step(
                ledger_path=root / "l3.json",
                skill_names=(),
                handler=lambda _slice: build_step_decision(
                    phase_delta="INIT_COMPLETE",
                    handoff_summary=f"Outcome: emailed {synthetic_email}.",
                ),
            )
            self.assertEqual(post_pii["status"], "blocked")
            self.assertIn("pii_leak_detected", post_pii["failure_ids"])
            self.assertFalse((root / "l3.json").exists())

            # 4. Clean state commits and persists cleanly.
            clean_ledger = root / "clean.json"
            clean = run_step(ledger_path=clean_ledger, skill_names=())
            self.assertEqual(clean["status"], "committed")
            self.assertEqual(load_state(clean_ledger)["phase"], "INIT_COMPLETE")

    def test_model_activation_gate_allows_empty_or_planned_and_catches_invalid_configs(
        self,
    ) -> None:
        """model_activation_gate passes live repo, empty/planned catalogs, and flags errors."""
        # Live repository passes cleanly with all-planned models (zero empty/active enforcement).
        self.assertEqual(model_activation_check(Path(".")), [])

        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            cat_dir = root / "catalogs"
            cat_dir.mkdir()
            for name in ("secrets.json", "telemetry.json", "input_formats.json", "harnesses.json"):
                (cat_dir / name).write_text(
                    (Path("catalogs") / name).read_text(encoding="utf-8"),
                    encoding="utf-8",
                )

            # Empty models list passes cleanly (zero empty-model enforcement).
            (cat_dir / "models.json").write_text(json.dumps({"models": []}), encoding="utf-8")
            self.assertEqual(model_activation_check(root), [])

            # Cycle and unknown target in fallback_chain are caught deterministically.
            cycle_models = [
                {"model_id": "slot_a", "fallback_chain": ["slot_b"]},
                {"model_id": "slot_b", "fallback_chain": ["slot_a", "missing_slot"]},
            ]
            chain_errors = find_fallback_chain_issues(cycle_models)
            self.assertTrue(any("cycle" in err for err in chain_errors))
            self.assertTrue(any("missing_slot" in err for err in chain_errors))

            # Active local Ollama slot with endpoint_url passes; missing endpoint fails.
            live_models = json.loads(Path("catalogs/models.json").read_text(encoding="utf-8"))
            local_slot = dict(live_models["models"][0])
            local_slot["status"] = "active"
            local_slot["fallback_chain"] = []
            (cat_dir / "models.json").write_text(
                json.dumps({"models": [local_slot]}), encoding="utf-8"
            )
            self.assertEqual(model_activation_check(root), [])

            no_endpoint = {**local_slot, "endpoint_url": None}
            self.assertTrue(
                any(
                    "endpoint_url" in err
                    for err in check_model_slot_readiness(no_endpoint, secret_adapters_by_id={})
                )
            )

            # Active cloud slot referencing a planned secret adapter fails; active secret passes.
            cloud_slot = dict(live_models["models"][2])
            cloud_slot["status"] = "active"
            (cat_dir / "models.json").write_text(
                json.dumps({"models": [cloud_slot]}), encoding="utf-8"
            )
            planned_secret_errs = model_activation_check(root)
            self.assertTrue(any("non-active secret adapter" in err for err in planned_secret_errs))

            secrets_data = json.loads((cat_dir / "secrets.json").read_text(encoding="utf-8"))
            for item in secrets_data["adapters"]:
                if item["id"] == "openbao":
                    item["status"] = "active"
            (cat_dir / "secrets.json").write_text(json.dumps(secrets_data), encoding="utf-8")
            self.assertEqual(model_activation_check(root), [])

            # Token window overflow and active telemetry with redact_pii=False are caught.
            overflow_slot = {**local_slot, "max_input_tokens": 40000}
            self.assertTrue(
                any(
                    "exceeds context_window" in err
                    for err in check_model_slot_readiness(overflow_slot, secret_adapters_by_id={})
                )
            )
            tel_data = json.loads((cat_dir / "telemetry.json").read_text(encoding="utf-8"))
            tel_data["telemetry"][0]["redact_pii"] = False
            (cat_dir / "telemetry.json").write_text(json.dumps(tel_data), encoding="utf-8")
            self.assertTrue(any("redact_pii=true" in err for err in model_activation_check(root)))


if __name__ == "__main__":
    unittest.main()
