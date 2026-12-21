"""Path intake, hopper fallback, resumable ledger, and dry-run triage staging."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.triage_parts.gdoc_reader import document_plain_text, read_idea_hopper
from adapters.triage_parts.path_reader import read_intake_path
from adapters.triage_parts.pipeline import TriageRequest, run_triage
from adapters.triage_parts.routing import choose_slots

_SKILL = {
    "skill_id": "hopper-affirmative-digest",
    "description": "Turn one hopper note into a single affirmative planned catalog digest.",
    "file_path": None,
    "is_core": False,
    "purpose": "Read one hopper note and emit one planned digest entry for later ingest.",
    "context_requirements": ["Read only the projected hopper note."],
    "exit_condition": "The digest validates as a planned skill with affirmative wording.",
    "applies_to_harnesses": ["dev"],
    "status": "planned",
    "version": "0.1.0",
    "steps": ["triage"],
}


def _feedback() -> dict[str, Any]:
    return {
        "pareto_frontier": ["slot_beta"],
        "slot_outcomes": {
            "slot_alpha": {"health_status": "degraded", "pass_rate": 0.2, "requests": 8},
            "slot_beta": {"health_status": "healthy", "pass_rate": 0.96, "requests": 3},
        },
    }


class PathAndHopperReaderTests(unittest.TestCase):
    def test_single_file_and_messy_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "solo.md").write_text("One plain idea.\n", encoding="utf-8")
            solo = read_intake_path(root / "solo.md")
            self.assertEqual(len(solo), 1)
            self.assertEqual(solo[0].title, "solo")
            nested = root / "notes"
            nested.mkdir()
            (nested / "ideas.md").write_text(
                "## First idea\nAlpha body\n## Second idea\nBeta body\n",
                encoding="utf-8",
            )
            (root / "note.txt").write_text("Loose note\n", encoding="utf-8")
            (root / "pile.json").write_text(
                json.dumps({"ideas": [{"title": "Json idea", "text": "From json"}]}),
                encoding="utf-8",
            )
            hidden = root / ".git"
            hidden.mkdir()
            (hidden / "secret.md").write_text("hidden idea\n", encoding="utf-8")
            items = read_intake_path(root)
            titles = [item.title for item in items]
            self.assertIn("First idea", titles)
            self.assertIn("Second idea", titles)
            self.assertIn("note", titles)
            self.assertIn("Json idea", titles)
            self.assertNotIn("hidden idea", "\n".join(item.raw_text for item in items))

    def test_google_doc_reader_waits_when_env_is_unset(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            notes: list[str] = []
            items = read_idea_hopper({}, notes.append, workspace=Path(empty))
        self.assertEqual(items, [])
        self.assertIn("IDEA_HOPPER_DOC_ID", notes[0])
        text = document_plain_text(
            {
                "body": {
                    "content": [
                        {
                            "paragraph": {
                                "paragraphStyle": {"namedStyleType": "HEADING_2"},
                                "elements": [{"textRun": {"content": "Hopper one\n"}}],
                            }
                        },
                        {
                            "paragraph": {
                                "elements": [
                                    {"textRun": {"content": "Details stay with the heading.\n"}}
                                ]
                            }
                        },
                    ]
                }
            }
        )
        self.assertIn("## Hopper one", text)


class TriagePipelineTests(unittest.TestCase):
    def test_feedback_ranks_the_healthy_frontier_slot_first(self) -> None:
        models = {
            "models": [
                {"model_id": "slot_alpha", "status": "planned"},
                {"model_id": "slot_beta", "status": "planned"},
                {"model_id": "slot_paused", "status": "paused"},
            ]
        }
        drafter, checker, ranked = choose_slots(
            models,
            {"routers": []},
            feedback=_feedback(),
            quota_state={},
        )
        self.assertEqual(drafter, "slot_beta")
        self.assertEqual(checker, "slot_alpha")
        self.assertEqual(ranked[0], "slot_beta")
        self.assertNotIn("slot_paused", ranked)

    def test_four_buckets_and_dry_run_staging(self) -> None:
        calls: list[tuple[str, str]] = []

        def complete(slot_id: str, prompt: str, stage: str) -> str:
            calls.append((slot_id, stage))
            if stage == "classify":
                return _bucket_for(prompt)
            if stage == "draft":
                return json.dumps({"skills": [_SKILL]})
            if stage == "check":
                return json.dumps(
                    {
                        "verdict": "approved",
                        "plain_english_summary": "The planned skill matches the contract.",
                        "checklist_evidence": [
                            {
                                "check_id": "contract_alignment",
                                "status": "pass",
                                "entry_id": _SKILL["skill_id"],
                                "evidence": "Planned skill fields and exit condition verified.",
                            }
                        ],
                    }
                )
            return json.dumps({"skills": [_SKILL]})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_ideas(root)
            report = run_triage(
                TriageRequest(
                    workspace_root=Path("."),
                    from_paths=(str(root),),
                    ledger_path=root / "ledger.json",
                    staged_dir=root / "staged",
                    complete=complete,
                    slots=("slot_beta", "slot_alpha"),
                    environ={},
                )
            )
            buckets = {row["source_ref"]: row["bucket"] for row in report["rows"]}
            self.assertEqual(
                buckets,
                {
                    "catalog.md": "mprovenai_catalog",
                    "roadmap.md": "mprovenai_roadmap",
                    "external.md": "external_ideas",
                    "repeat.md": "skip",
                },
            )
            self.assertTrue(
                all(slot == "slot_beta" for slot, stage in calls if stage == "classify")
            )
            self.assertIn(("slot_alpha", "check"), calls)
            self.assertEqual(report["ingest_status"], "validated")
            self.assertFalse(report["catalogs_mutated"])
            self.assertTrue(report["dry_run"])
            staged = Path(report["staged_path"])
            self.assertTrue(staged.is_file())
            payload = json.loads(staged.read_text(encoding="utf-8"))
            self.assertEqual(payload["batch"]["skills"][0]["status"], "planned")
            stored = json.loads((root / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(len(stored["items"]), 4)

    def test_schema_repair_runs_once_and_ledger_honors_limit(self) -> None:
        stages: list[str] = []

        def complete(_slot: str, _prompt: str, stage: str) -> str:
            stages.append(stage)
            if stage == "classify":
                return json.dumps(
                    {
                        "bucket": "mprovenai_catalog",
                        "rationale": "This note fits one planned skill.",
                    }
                )
            if stage == "draft":
                broken = {key: value for key, value in _SKILL.items() if key != "skill_id"}
                return json.dumps({"skills": [broken]})
            return json.dumps({"skills": [_SKILL]})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "ideas"
            folder.mkdir()
            for name in ("one", "two", "three"):
                (folder / f"{name}.txt").write_text(f"{name} idea body\n", encoding="utf-8")
            first = run_triage(
                TriageRequest(
                    workspace_root=Path("."),
                    from_paths=(str(folder),),
                    limit=1,
                    ledger_path=root / "ledger.json",
                    staged_dir=root / "staged",
                    complete=complete,
                    slots=("slot_beta", "slot_alpha"),
                )
            )
            self.assertEqual(first["processed_count"], 1)
            self.assertEqual(stages.count("repair"), 1)
            self.assertEqual(first["ingest_status"], "validated")
            second = run_triage(
                TriageRequest(
                    workspace_root=Path("."),
                    from_paths=(str(folder),),
                    limit=5,
                    ledger_path=root / "ledger.json",
                    staged_dir=root / "staged",
                    complete=complete,
                    slots=("slot_beta",),
                )
            )
            self.assertEqual(second["processed_count"], 2)
            again = run_triage(
                TriageRequest(
                    workspace_root=Path("."),
                    from_paths=(str(folder),),
                    limit=1,
                    reprocess=True,
                    ledger_path=root / "ledger.json",
                    staged_dir=root / "staged",
                    complete=lambda _s, _p, stage: (
                        json.dumps(
                            {
                                "bucket": "external_ideas",
                                "rationale": "This note belongs outside the repository.",
                            }
                        )
                        if stage == "classify"
                        else ""
                    ),
                    slots=("slot_beta",),
                )
            )
            self.assertEqual(again["processed_count"], 1)
            self.assertEqual(again["rows"][0]["bucket"], "external_ideas")


def _bucket_for(prompt: str) -> str:
    if "Catalog idea" in prompt:
        bucket, rationale = "mprovenai_catalog", "This idea fits one planned catalog entry."
    elif "Roadmap idea" in prompt:
        bucket, rationale = "mprovenai_roadmap", "This idea fits a future roadmap slice."
    elif "External idea" in prompt:
        bucket, rationale = "external_ideas", "This idea belongs outside the repository."
    else:
        bucket, rationale = "skip", "This idea repeats an existing catalog ID."
    return json.dumps({"bucket": bucket, "rationale": rationale})


def _write_ideas(root: Path) -> None:
    mapping = {
        "catalog.md": "## Catalog idea\nAdd a digest skill.\n",
        "roadmap.md": "## Roadmap idea\nAdd a later slice.\n",
        "external.md": "## External idea\nTrack a separate tool.\n",
        "repeat.md": "## Repeat idea\nRepeat an existing ID.\n",
    }
    for name, text in mapping.items():
        (root / name).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
