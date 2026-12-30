"""Secret handoff, contract prompts, fail-closed checks, and hopper publish."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from adapters.cli import build_unified_cli_parser
from adapters.triage_parts import cli as triage_cli
from adapters.triage_parts.classify import classify_item
from adapters.triage_parts.complete import CompleterConfig, build_live_completer
from adapters.triage_parts.draft import stage_catalog_batch
from adapters.triage_parts.gdoc_reader import items_from_hopper_text, resolve_hopper_settings
from adapters.triage_parts.gdoc_stamp import build_stamp_requests, stamp_hopper_document
from adapters.triage_parts.items import make_item
from adapters.triage_parts.pipeline import TriageRequest, run_triage
from adapters.triage_parts.prompts import (
    classify_prompt,
    contract_id_excerpt,
    contract_schema_excerpt,
    draft_prompt,
    repair_prompt,
)
from adapters.triage_parts.publish import PublishHooks, PublishJob, publish_approved_batch
from adapters.triage_parts.publish_git import summarize_rows
from adapters.triage_parts.secret_handoff import probe_ready_backends, select_handoff_backend
from adapters.triage_parts.summary import format_triage_summary
from adapters.triage_parts.text_split import split_markdown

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
_SECRETS = {
    "adapters": [
        {"id": "bitwarden", "status": "active", "preference_rank": 1},
        {"id": "os_keyring", "status": "active", "preference_rank": 2},
        {"id": "local_env", "status": "active", "preference_rank": 3},
        {"id": "openbao", "status": "planned", "preference_rank": 4},
    ]
}
_READY = {"bitwarden": True, "os_keyring": False, "local_env": True}
_SCHEMA = "## Envelope\n\nSubmit one JSON object.\n\nRequired fields: skill_id\n"


def _slot(model_id: str) -> dict[str, str]:
    return {
        "model_id": model_id,
        "adapter_type": "openai_compatible",
        "secret_ref": "secret://local_env/provider/api_key",
        "endpoint_url": "https://example.test/v1",
    }


def _item(title: str = "Catalog idea") -> Any:
    return make_item(
        source_type="path",
        source_ref="note.md",
        title=title,
        raw_text="Add a digest skill.",
    )


class _Adapter:
    """Records secret refs and raises KeyError for selected slots or backends."""

    def __init__(self, fail_ids: set[str] | None = None, fail_backends: set[str] | None = None):
        self.refs: list[tuple[str, str]] = []
        self.fail_ids = fail_ids or set()
        self.fail_backends = fail_backends or set()

    def invoke(self, request: Any, secret_resolver: Any = None) -> SimpleNamespace:
        _ = secret_resolver
        ref = str(request.secret_ref or "")
        self.refs.append((request.model_id, ref))
        backend = ref.split("/")[2] if ref.startswith("secret://") else ""
        if request.model_id in self.fail_ids or backend in self.fail_backends:
            raise KeyError("missing secret")
        return SimpleNamespace(
            delta={"bucket": "skip", "rationale": "Ready for a later pass."},
            raw_text_redacted="",
        )


class _Git:
    """Scripted git and gh responses for the publish flow."""

    def __init__(self, dirty: str = "", fail_pr: bool = False):
        self.calls: list[tuple[str, ...]] = []
        self.dirty = dirty
        self.fail_pr = fail_pr

    def __call__(self, argv: Any, _cwd: Path) -> tuple[int, str, str]:
        command = tuple(argv)
        self.calls.append(command)
        if command[:2] == ("git", "status"):
            return 0, self.dirty, ""
        if command[:2] == ("git", "rev-parse"):
            return 0, "main\n", ""
        if command[:2] == ("gh", "--version"):
            return 0, "gh version 2\n", ""
        if command[:2] == ("gh", "pr"):
            if self.fail_pr:
                return 1, "", "held"
            return 0, "https://github.com/markprovenzano/mprovenAI/pull/128\n", ""
        return 0, "", ""


def _clock() -> datetime:
    return datetime(2026, 12, 17, 23, 30, tzinfo=UTC)


def _joined(calls: list[tuple[str, ...]]) -> str:
    return "\n".join(" ".join(command) for command in calls)


class SecretHandoffTests(unittest.TestCase):
    def test_backend_order_follows_ready_active_backends(self) -> None:
        flags = probe_ready_backends({"BW_SESSION": "session-token"})
        self.assertTrue(flags["bitwarden"])
        self.assertTrue(flags["local_env"])
        self.assertFalse(probe_ready_backends({"BW_SESSION": ""})["bitwarden"])
        self.assertEqual(
            select_handoff_backend(None, _SECRETS, ready=_READY),
            "bitwarden",
        )
        self.assertEqual(
            select_handoff_backend(
                None,
                _SECRETS,
                ready={"bitwarden": False, "os_keyring": True, "local_env": True},
            ),
            "os_keyring",
        )
        self.assertEqual(select_handoff_backend("local_env", _SECRETS, ready=_READY), "local_env")
        with self.assertRaises(ValueError):
            select_handoff_backend("vault", _SECRETS, ready=_READY)

    def test_missing_secret_fails_over_backend_then_slot(self) -> None:
        backend_adapter = _Adapter(fail_backends={"bitwarden"})
        complete = build_live_completer(
            [_slot("slot_ready")],
            CompleterConfig(
                secrets_catalog=_SECRETS,
                ready=_READY,
                adapter=backend_adapter,
                environ={},
            ),
        )
        text = complete("slot_ready", "Classify this idea.", "classify")
        self.assertIn("skip", text)
        self.assertEqual(
            backend_adapter.refs,
            [
                ("slot_ready", "secret://bitwarden/provider/api_key"),
                ("slot_ready", "secret://local_env/provider/api_key"),
            ],
        )
        slot_adapter = _Adapter(fail_ids={"slot_missing"})
        failover = build_live_completer(
            [_slot("slot_missing"), _slot("slot_ready")],
            CompleterConfig(
                secret_backend="bitwarden",
                secrets_catalog=_SECRETS,
                ready={"bitwarden": True, "os_keyring": False, "local_env": False},
                adapter=slot_adapter,
                environ={},
            ),
        )
        classified = classify_item(_item(), ("slot_missing", "slot_ready"), failover, "ids")
        self.assertEqual(classified["slot_id"], "slot_ready")
        self.assertIn(
            ("slot_missing", "secret://bitwarden/provider/api_key"),
            slot_adapter.refs,
        )


class PromptAndSplitTests(unittest.TestCase):
    def test_prompts_include_the_full_contract_and_every_model_id(self) -> None:
        root = Path(".")
        excerpt = contract_id_excerpt(root)
        schema = contract_schema_excerpt(root)
        self.assertIn("local_vllm_high_throughput", excerpt)
        self.assertIn("cloud_zai_glm_4_5_flash", excerpt)
        self.assertIn("Required fields", schema)
        self.assertIn("## Envelope", schema)
        self.assertIn("Positive framing", schema)
        self.assertNotIn("## Existing IDs", schema)
        item = _item()
        classify = classify_prompt(item, excerpt)
        drafted = draft_prompt([item], excerpt, schema)
        repaired = repair_prompt({"skills": [_SKILL]}, ["Add the required skill_id."], schema)
        for prompt in (classify, drafted):
            self.assertIn("local_vllm_high_throughput", prompt)
            self.assertIn("`cloud_zai_glm_4_5_flash`", prompt)
        self.assertIn("Required fields", drafted)
        self.assertIn("Positive framing", repaired)
        self.assertIn("Add the required skill_id.", repaired)
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / "docs"
            docs.mkdir()
            ids = "\n".join(f"- `model-{index}`" for index in range(100))
            (docs / "INGESTION_CONTRACT.md").write_text(
                f"## Envelope\n\nSubmit one JSON object.\n\n## Existing IDs\n\n{ids}\n",
                encoding="utf-8",
            )
            long_excerpt = contract_id_excerpt(Path(tmp))
            self.assertIn("`model-99`", long_excerpt)
            self.assertIn("`model-99`", classify_prompt(item, long_excerpt))

    def test_heading_only_and_stamped_sections_stay_out(self) -> None:
        text = "\n".join(
            [
                "## mprovenAI Catalog Intake Pitches",
                "",
                "## Fresh idea",
                "Add a digest skill.",
                "## [Triage: skipped] Old idea",
                "Already stamped in the heading.",
                "## Stamped body",
                "[Triage: roadmap]",
                "Keep this for later.",
            ]
        )
        self.assertEqual([title for title, _body in split_markdown(text, "hopper")], ["Fresh idea"])
        self.assertEqual(split_markdown("## mprovenAI Catalog Intake Pitches\n", "hopper"), [])
        items = items_from_hopper_text(text, "doc-1")
        self.assertEqual([item.title for item in items], ["Fresh idea"])


class CheckerHoldTests(unittest.TestCase):
    def test_changes_requested_repairs_once_and_blocked_holds(self) -> None:
        repairs: list[str] = []
        checks = {"count": 0}

        def complete(_slot: str, prompt: str, stage: str) -> str:
            if stage == "draft":
                return json.dumps({"skills": [_SKILL]})
            if stage == "check":
                checks["count"] += 1
                verdict = "approved" if checks["count"] > 1 else "changes_requested"
                return json.dumps(
                    {
                        "verdict": verdict,
                        "checklist_evidence": (
                            [
                                {
                                    "check_id": "contradiction_scan",
                                    "status": "pass",
                                    "entry_id": _SKILL["skill_id"],
                                    "evidence": "Verified purpose and exit condition cleanly.",
                                }
                            ]
                            if verdict == "approved"
                            else []
                        ),
                        "defects": (
                            []
                            if verdict == "approved"
                            else [
                                {
                                    "entry_id": _SKILL["skill_id"],
                                    "check_id": "schema_completeness",
                                    "detail": "Add the required purpose field.",
                                }
                            ]
                        ),
                        "plain_english_summary": "Add the required purpose field.",
                    }
                )
            repairs.append(prompt)
            return json.dumps({"skills": [_SKILL]})

        approved = stage_catalog_batch(
            [_item()],
            ("drafter", "checker"),
            complete,
            Path("."),
            ("existing-ids", _SCHEMA),
        )
        self.assertTrue(approved["staged"])
        self.assertEqual(approved["checker_verdict"], "approved")
        self.assertEqual(len(repairs), 1)
        self.assertIn("Add the required purpose field.", repairs[0])
        self.assertIn("Required fields", repairs[0])

        def blocked(_slot: str, _prompt: str, stage: str) -> str:
            if stage == "repair":
                raise AssertionError(stage)
            if stage == "check":
                return json.dumps(
                    {
                        "verdict": "blocked",
                        "plain_english_summary": "The batch stays in review.",
                    }
                )
            return json.dumps({"skills": [_SKILL]})

        held = stage_catalog_batch(
            [_item()],
            ("drafter", "checker"),
            blocked,
            Path("."),
            ("existing-ids", _SCHEMA),
        )
        self.assertFalse(held["staged"])
        self.assertEqual(held["checker_verdict"], "blocked")
        self.assertIsNone(held["batch"])

    def test_second_changes_requested_keeps_the_batch_held(self) -> None:
        stages: list[str] = []

        def complete(_slot: str, _prompt: str, stage: str) -> str:
            stages.append(stage)
            if stage == "check":
                return json.dumps(
                    {
                        "verdict": "changes_requested",
                        "plain_english_summary": "Add the required purpose field.",
                    }
                )
            return json.dumps({"skills": [_SKILL]})

        held = stage_catalog_batch(
            [_item()],
            ("drafter", "checker"),
            complete,
            Path("."),
            ("existing-ids", _SCHEMA),
        )
        self.assertFalse(held["staged"])
        self.assertEqual(stages.count("repair"), 1)
        self.assertEqual(stages.count("check"), 2)


class HopperConfigAndStampTests(unittest.TestCase):
    def test_config_file_fills_missing_environment_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "hopper-service-account.json"
            key.write_text('{"client_email":"hopper@example.com"}\n', encoding="utf-8")
            ledger = root / "ledger"
            ledger.mkdir()
            (ledger / "hopper_config.json").write_text(
                json.dumps(
                    {
                        "document_id": "doc-from-config",
                        "service_account_file": str(key),
                    }
                ),
                encoding="utf-8",
            )
            resolved = resolve_hopper_settings({}, root)
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved[1], "doc-from-config")
            self.assertIn("hopper@example.com", resolved[0])
            env = {
                "IDEA_HOPPER_DOC_ID": "doc-from-env",
                "GOOGLE_SERVICE_ACCOUNT_JSON": '{"client_email":"env@example.com"}',
            }
            from_env = resolve_hopper_settings(env, root)
            assert from_env is not None
            self.assertEqual(from_env[0], '{"client_email":"env@example.com"}')
            self.assertEqual(from_env[1], "doc-from-env")

    def test_stamp_inserts_outcome_lines_under_matching_headings(self) -> None:
        document = {
            "body": {
                "content": [
                    _heading(1, 40, "mprovenAI Catalog Intake Pitches"),
                    _heading(40, 70, "Catalog idea"),
                    _body(70, 100, "Add a digest skill.\n"),
                    _heading(100, 130, "Roadmap idea"),
                    _body(130, 160, "A later slice.\n"),
                    _heading(160, 190, "Repeat idea"),
                    _body(190, 220, "[Triage: skipped]\n"),
                ]
            }
        }
        rows = [
            {"title": "Catalog idea", "bucket": "mprovenai_catalog"},
            {"title": "Roadmap idea", "bucket": "mprovenai_roadmap"},
            {"title": "Repeat idea", "bucket": "skip"},
        ]
        payload = build_stamp_requests(
            document,
            rows,
            "https://github.com/markprovenzano/mprovenAI/pull/128",
        )
        texts = [request["insertText"]["text"] for request in payload["requests"]]
        indexes = [request["insertText"]["location"]["index"] for request in payload["requests"]]
        self.assertEqual(texts, ["[Triage: roadmap]\n", "[Triage: PR #128]\n"])
        self.assertEqual(indexes, [130, 70])
        transport = _Docs(document)
        notice: list[str] = []
        status = stamp_hopper_document(
            {
                "IDEA_HOPPER_DOC_ID": "doc-1",
                "GOOGLE_SERVICE_ACCOUNT_JSON": '{"client_email":"hopper@example.com"}',
            },
            Path("."),
            rows,
            "https://github.com/markprovenzano/mprovenAI/pull/128",
            notice.append,
            transport=transport,
        )
        self.assertEqual(status, "stamped")
        self.assertEqual(transport.document_id, "doc-1")
        self.assertEqual(transport.body["requests"][0]["insertText"]["text"], "[Triage: roadmap]\n")


class PublishFlowTests(unittest.TestCase):
    def test_dirty_tree_holds_before_branch_or_ingest(self) -> None:
        git = _Git(dirty=" M catalogs/models.json\n")
        applied = {"called": False}

        def apply_batch(_batch: MappingLike, _workspace: Path) -> dict[str, str]:
            applied["called"] = True
            return {"status": "applied"}

        report = _publish(git, apply_batch, lambda _workspace: (0, "PASS"), lambda *_args: "")
        self.assertEqual(report["publish_status"], "held")
        self.assertIn("clean working tree", report["summary"])
        self.assertFalse(applied["called"])
        self.assertEqual([command[:2] for command in git.calls], [("git", "status")])

    def test_gate_failure_restores_the_original_branch(self) -> None:
        git = _Git()
        stamped = {"called": False}

        def stamp(*_args: Any) -> str:
            stamped["called"] = True
            return "stamped"

        report = _publish(git, _apply, lambda _workspace: (1, "HIT complexity_cap"), stamp)
        rendered = _joined(git.calls)
        self.assertEqual(report["publish_status"], "held")
        self.assertIn("back on the original branch", report["summary"])
        self.assertIn("git checkout -b ingest/hopper-20261217-233000", rendered)
        self.assertIn("git checkout -- catalogs docs/INGESTION_CONTRACT.md", rendered)
        self.assertIn("git clean -fd -- catalogs", rendered)
        self.assertIn("git checkout main", rendered)
        self.assertIn("git branch -D ingest/hopper-20261217-233000", rendered)
        self.assertNotIn("git push", rendered)
        self.assertNotIn("gh pr create", rendered)
        self.assertFalse(stamped["called"])

    def test_publish_opens_a_pull_request_and_stamps(self) -> None:
        git = _Git()
        stamped: dict[str, Any] = {}

        def stamp(_env: Any, _workspace: Path, rows: Any, pr_url: str, _notice: Any) -> str:
            stamped["url"] = pr_url
            stamped["rows"] = list(rows)
            return "stamped"

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger" / "triage_ledger.json"
            report = _publish(git, _apply, lambda _workspace: (0, "PASS"), stamp, ledger)
            stored = json.loads(ledger.read_text(encoding="utf-8"))
        rendered = _joined(git.calls)
        self.assertEqual(report["publish_status"], "opened")
        self.assertEqual(
            report["pr_url"],
            "https://github.com/markprovenzano/mprovenAI/pull/128",
        )
        self.assertFalse(report["dry_run"])
        self.assertFalse(report["catalogs_mutated"])
        self.assertIn("--repo markprovenzano/mprovenAI", rendered)
        self.assertNotIn("markprovenzano/ideas", rendered)
        self.assertIn("git push -u origin HEAD", rendered)
        self.assertIn("Added: Catalog idea", rendered)
        self.assertIn("Already recorded: Repeat idea", rendered)
        self.assertNotIn("git branch -D", rendered)
        self.assertEqual(stamped["url"], report["pr_url"])
        self.assertEqual(stored["latest_pr_url"], report["pr_url"])
        self.assertIn("Pull request:", format_triage_summary(report))
        self.assertIn("Added: Catalog idea", summarize_rows(_rows()))

    def test_pipeline_publish_uses_hooks_and_leaves_the_worktree(self) -> None:
        before = _git_status()
        git = _Git()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "ideas"
            folder.mkdir()
            note = folder / "catalog.md"
            note.write_text("## Catalog idea\nAdd a digest skill.\n", encoding="utf-8")
            report = run_triage(
                TriageRequest(
                    workspace_root=Path("."),
                    from_paths=(str(folder),),
                    ledger_path=root / "ledger.json",
                    staged_dir=root / "staged",
                    complete=_approving_complete,
                    slots=("slot_beta", "slot_alpha"),
                    publish=True,
                    publish_hooks=PublishHooks(
                        run_command=git,
                        apply_batch=_apply,
                        export_contract=lambda workspace: (
                            workspace / "docs" / "INGESTION_CONTRACT.md"
                        ),
                        run_gates=lambda _workspace: (0, "PASS"),
                        stamp_doc=lambda *_args: "stamped",
                        clock=_clock,
                    ),
                )
            )
            stored = json.loads((root / "ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(report["pr_url"], "https://github.com/markprovenzano/mprovenAI/pull/128")
        self.assertEqual(stored["latest_pr_url"], report["pr_url"])
        self.assertIn("git checkout -b ingest/hopper-20261217-233000", _joined(git.calls))
        self.assertEqual(_git_status(), before)

    def test_cli_forwards_secret_backend_and_publish(self) -> None:
        args = build_unified_cli_parser().parse_args(
            ["triage", "--from-gdoc", "--publish", "--secret-backend", "bitwarden", "--limit", "5"]
        )
        self.assertTrue(args.publish)
        self.assertEqual(args.secret_backend, "bitwarden")
        captured: dict[str, Any] = {}

        def fake(request: TriageRequest | None = None) -> dict[str, Any]:
            captured["request"] = request
            return {"status": "completed", "rows": [], "summary": "Ready.", "dry_run": True}

        original = triage_cli.run_triage
        triage_cli.run_triage = fake
        try:
            code = triage_cli.handle_triage(
                SimpleNamespace(
                    from_path=[],
                    from_gdoc=True,
                    limit=5,
                    reprocess=False,
                    secret_backend="bitwarden",
                    publish=True,
                    workspace=".",
                    json_output=True,
                )
            )
        finally:
            triage_cli.run_triage = original
        self.assertEqual(code, 0)
        self.assertEqual(captured["request"].secret_backend, "bitwarden")
        self.assertTrue(captured["request"].publish)


MappingLike = Mapping[str, Any]


def _heading(start: int, end: int, title: str) -> dict[str, Any]:
    return {
        "startIndex": start,
        "endIndex": end,
        "paragraph": {
            "paragraphStyle": {"namedStyleType": "HEADING_2"},
            "elements": [{"textRun": {"content": f"{title}\n"}}],
        },
    }


def _body(start: int, end: int, text: str) -> dict[str, Any]:
    return {
        "startIndex": start,
        "endIndex": end,
        "paragraph": {"elements": [{"textRun": {"content": text}}]},
    }


class _Docs:
    def __init__(self, document: dict[str, Any]):
        self.document = document
        self.document_id = ""
        self.body: dict[str, Any] = {}

    def fetch_document(self, document_id: str) -> dict[str, Any]:
        self.document_id = document_id
        return self.document

    def apply_update(self, document_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.document_id = document_id
        self.body = body
        return {}


def _rows() -> list[dict[str, str]]:
    return [
        {"title": "Catalog idea", "bucket": "mprovenai_catalog", "content_hash": "a"},
        {"title": "Repeat idea", "bucket": "skip", "content_hash": "b"},
    ]


def _apply(_batch: MappingLike, _workspace: Path) -> dict[str, str]:
    return {"status": "applied"}


def _publish(
    git: _Git,
    apply_batch: Any,
    gates: Any,
    stamp: Any,
    ledger: Path | None = None,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = ledger or (root / "triage_ledger.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"version": 1, "items": {}}\n', encoding="utf-8")
        job = PublishJob(
            workspace=root,
            batch={"skills": [_SKILL]},
            rows=_rows(),
            run_id="run-1",
            ledger_path=path,
            hooks=PublishHooks(
                run_command=git,
                apply_batch=apply_batch,
                export_contract=lambda workspace: workspace / "docs" / "INGESTION_CONTRACT.md",
                run_gates=gates,
                stamp_doc=stamp,
                clock=_clock,
            ),
            notice=lambda _message: None,
            environ={},
        )
        return publish_approved_batch(job)


def _approving_complete(_slot: str, prompt: str, stage: str) -> str:
    if stage == "classify":
        bucket = "mprovenai_catalog" if "Catalog idea" in prompt else "skip"
        rationale = "This idea fits one planned catalog entry."
        return json.dumps({"bucket": bucket, "rationale": rationale})
    if stage == "check":
        return json.dumps(
            {
                "verdict": "approved",
                "checklist_evidence": [
                    {
                        "check_id": "contradiction_scan",
                        "status": "pass",
                        "entry_id": _SKILL["skill_id"],
                        "evidence": "Verified clean slug, concrete exit condition, and schema.",
                    }
                ],
                "defects": [],
                "plain_english_summary": "The planned skill matches the contract.",
            }
        )
    return json.dumps({"skills": [_SKILL]})


def _git_status() -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout


if __name__ == "__main__":
    unittest.main()
