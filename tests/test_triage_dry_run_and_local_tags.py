"""Unit tests for triage dry-run/publish ledger behavior and local :latest tag matching."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.onboarding_parts.discovery import discover_local_runtime_models, run_runtime_doctor
from adapters.onboarding_parts.slots import match_local_model_tag, resolve_model_slot_profile
from adapters.transport import HttpTransportResponse
from adapters.triage_parts.pipeline import TriageRequest, run_triage
from adapters.triage_parts.publish import PublishHooks

from mprovenAI.harness.gates import negative_framing_detector

_SKILL = {
    "skill_id": "hopper-dry-run-publish-skill",
    "description": "Verify dry-run staging followed by immediate publish.",
    "file_path": None,
    "is_core": False,
    "purpose": "Confirm dry-run hashes remain eligible for immediate publish.",
    "context_requirements": ["Read only the projected hopper note."],
    "exit_condition": "The planned skill publishes cleanly on the follow-up run.",
    "applies_to_harnesses": ["dev"],
    "status": "planned",
    "version": "0.1.0",
    "steps": ["triage"],
}
_SEC = {"adapters": [{"id": "local_env", "status": "active", "preference_rank": 1}]}


def _git_ok(argv: Any, _cwd: Path) -> tuple[int, str, str]:
    cmd = tuple(argv)
    if cmd[:2] == ("git", "status"):
        return 0, "", ""
    if cmd[:2] == ("git", "rev-parse"):
        return 0, "main\n", ""
    if cmd[:2] == ("gh", "--version"):
        return 0, "gh version 2\n", ""
    if cmd[:2] == ("gh", "pr"):
        return 0, "https://github.com/markprovenzano/mprovenAI/pull/129\n", ""
    return 0, "", ""


def _approving_complete(_slot: str, prompt: str, stage: str) -> str:
    if stage == "classify":
        return json.dumps(
            {
                "bucket": "mprovenai_catalog" if "Catalog" in prompt else "external_ideas",
                "rationale": "Matches planned skill contract.",
            }
        )
    if stage == "check":
        return json.dumps(
            {
                "verdict": "approved",
                "checklist_evidence": [
                    {
                        "check_id": "contradiction_scan",
                        "status": "pass",
                        "entry_id": _SKILL["skill_id"],
                        "evidence": "Verified clean slug and schema compliance.",
                    }
                ],
                "defects": [],
                "plain_english_summary": "Matches planned catalog schema.",
            }
        )
    return json.dumps({"skills": [_SKILL]})


class TriageDryRunThenPublishTests(unittest.TestCase):
    """Dry runs stage without permanently locking hashes; immediate --publish succeeds."""

    def test_dry_run_followed_by_publish_publishes_staged_items_and_reprocess_staged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ideas = root / "ideas"
            ideas.mkdir()
            (ideas / "a.md").write_text("## Catalog one\nAdd a planned skill.\n", encoding="utf-8")
            (ideas / "b.md").write_text(
                "## External two\nTrack a separate tool.\n", encoding="utf-8"
            )
            ledger, staged = root / "triage_ledger.json", root / "staged"
            base_kw: dict[str, Any] = {
                "workspace_root": Path("."),
                "from_paths": (str(ideas),),
                "limit": 10,
                "ledger_path": ledger,
                "staged_dir": staged,
                "complete": _approving_complete,
                "slots": ("slot_a", "slot_b"),
            }

            dry = run_triage(TriageRequest(**base_kw))
            self.assertEqual(dry["processed_count"], 2)
            self.assertTrue(dry["dry_run"])
            stored_dry = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertTrue(all(r["published"] is False for r in stored_dry["items"].values()))
            self.assertTrue(
                all(r["ledger_state"] == "staged" for r in stored_dry["items"].values())
            )

            self.assertEqual(run_triage(TriageRequest(**base_kw))["processed_count"], 0)
            re_staged = run_triage(TriageRequest(**base_kw, reprocess_staged=True))
            self.assertEqual(re_staged["processed_count"], 2)

            hooks = PublishHooks(
                run_command=_git_ok,
                apply_batch=lambda _b, _w: {"status": "applied"},
                export_contract=lambda w: w / "docs" / "INGESTION_CONTRACT.md",
                run_gates=lambda _w: (0, "PASS"),
                stamp_doc=lambda *_a: "stamped",
                clock=lambda: datetime(2026, 12, 20, 12, 0, tzinfo=UTC),
            )
            pub = run_triage(TriageRequest(**base_kw, publish=True, publish_hooks=hooks))
            self.assertEqual(pub["processed_count"], 2)
            self.assertEqual(pub["publish_status"], "opened")
            self.assertEqual(pub["pr_url"], "https://github.com/markprovenzano/mprovenAI/pull/129")

            stored_pub = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertTrue(all(r["published"] is True for r in stored_pub["items"].values()))
            self.assertTrue(
                all(r["ledger_state"] == "published" for r in stored_pub["items"].values())
            )
            pub_repeat = run_triage(
                TriageRequest(**base_kw, reprocess_staged=True, publish=True, publish_hooks=hooks)
            )
            self.assertEqual(pub_repeat["processed_count"], 0)


class LocalModelTagMatchingTests(unittest.TestCase):
    """Graceful :latest normalization and concise single-line local action guidance."""

    def test_muse_glimmer_auto_matches_latest_tag_and_missing_model_action(self) -> None:
        synth_base = "synth-local-1.5"
        synth_latest = f"{synth_base}:latest"
        self.assertEqual(
            match_local_model_tag(synth_base, [synth_latest]),
            synth_latest,
        )
        self.assertEqual(
            match_local_model_tag(synth_latest, [synth_base]),
            synth_base,
        )
        models_cat = {
            "models": [
                {
                    "model_id": "local_gpu_default",
                    "provider": "local_gpu",
                    "adapter_type": "ollama",
                    "endpoint_url": "http://localhost:11434/v1",
                    "upstream_model": None,
                    "api_path": "/v1/chat/completions",
                    "health_paths": ["/v1/models", "/models"],
                    "privacy_tier": "local_only",
                    "status": "planned",
                }
            ]
        }

        def probe_latest(_u: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
            body = json.dumps({"data": [{"id": synth_latest}]})
            return HttpTransportResponse(200, body, {}, latency_ms=5)

        env = {"MPROVENAI_LOCAL_MODEL": synth_base}
        disc = discover_local_runtime_models(
            models_cat,
            onboarding_profiles={"profiles": []},
            probe_transport=probe_latest,
            env_getter=env.get,
        )
        self.assertEqual(disc["resolved_local_models"]["local_gpu_default"], synth_latest)
        self.assertIsNone(disc["local_action_message"])

        doc = run_runtime_doctor(
            models_cat,
            secrets_catalog=_SEC,
            onboarding_profiles={"profiles": []},
            probe_transport=probe_latest,
            env_getter=env.get,
        )
        self.assertEqual(doc["ready_local_slots"], ["local_gpu_default"])
        self.assertEqual(doc["resolved_local_models"]["local_gpu_default"], synth_latest)
        self.assertEqual(doc["slot_diagnostics"][0]["upstream_model"], synth_latest)
        self.assertEqual(doc["next_steps"], [])

        with patch.dict(os.environ, env, clear=False):
            resolved = resolve_model_slot_profile(
                models_cat,
                "local_gpu_default",
                onboarding_profiles={"profiles": []},
                discovered_models=[synth_latest],
            )
        self.assertEqual(resolved["upstream_model"], synth_latest)

        missing_doc = run_runtime_doctor(
            models_cat,
            secrets_catalog=_SEC,
            onboarding_profiles={"profiles": []},
            probe_transport=probe_latest,
            env_getter={"MPROVENAI_LOCAL_MODEL": "missing-model-70b"}.get,
        )
        self.assertEqual(len(missing_doc["next_steps"]), 1)
        self.assertIn(
            f'$env:MPROVENAI_LOCAL_MODEL = "{synth_latest}"',
            missing_doc["next_steps"][0],
        )
        self.assertEqual(negative_framing_detector(missing_doc["next_steps"][0]), [])


if __name__ == "__main__":
    unittest.main()
