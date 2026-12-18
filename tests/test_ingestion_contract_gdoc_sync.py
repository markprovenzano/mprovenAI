"""Google Doc sync helper, workflow contract, and external-workspace build detection."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from adapters.cli import build_argv, build_unified_cli_parser
from adapters.ingest_parts.gdoc_sync import (
    SKIP_NOTICE,
    format_document_replacement,
    sync_ingestion_contract,
)

_WORKFLOW = Path(".github/workflows/sync-ingestion-contract.yml")
_SECRET_MARKERS = (
    "secrets.GOOGLE_SERVICE_ACCOUNT_JSON",
    "secrets.INGESTION_CONTRACT_DOC_ID",
)
_PATH_FILTERS = (
    "catalogs/**",
    "adapters/ingest_parts/**",
    "docs/INGESTION_CONTRACT.md",
)


class ExternalWorkspaceBuildTests(unittest.TestCase):
    def test_build_enables_external_workspace_outside_the_repository(self) -> None:
        parser = build_unified_cli_parser()
        repo = Path(__file__).resolve().parents[1]
        inside = build_argv(
            parser.parse_args(["build", "Edit the helper.", "--workspace", str(repo), "--dry-run"])
        )
        self.assertIn("--auto-probe", inside)
        self.assertIn("--dry-run", inside)
        self.assertNotIn("--external-workspace", inside)
        with tempfile.TemporaryDirectory() as tmp:
            outside = build_argv(
                parser.parse_args(["build", "Edit the helper.", "--workspace", tmp, "--dry-run"])
            )
        self.assertIn("--external-workspace", outside)
        self.assertIn("--dry-run", outside)
        self.assertIn(tmp, outside)


class _RecordingTransport:
    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self.document_id = ""
        self.payload: dict[str, Any] | None = None

    def fetch_document(self, document_id: str) -> dict[str, Any]:
        self.document_id = document_id
        return self.document

    def apply_update(self, document_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.document_id = document_id
        self.payload = body
        return {"replies": []}


class IngestionContractSyncTests(unittest.TestCase):
    def test_missing_secrets_skip_cleanly(self) -> None:
        notices: list[str] = []
        cases: tuple[dict[str, str], ...] = (
            {},
            {"GOOGLE_SERVICE_ACCOUNT_JSON": "   "},
            {"INGESTION_CONTRACT_DOC_ID": "configured-document"},
        )
        for environ in cases:
            code = sync_ingestion_contract(environ=environ, notice=notices.append)
            self.assertEqual(code, 0)
        self.assertEqual(notices, [SKIP_NOTICE, SKIP_NOTICE, SKIP_NOTICE])

    def test_configured_sync_formats_a_body_replacement(self) -> None:
        document = {"body": {"content": [{"startIndex": 1, "endIndex": 12}]}}
        transport = _RecordingTransport(document)
        notices: list[str] = []
        code = sync_ingestion_contract(
            environ={
                "GOOGLE_SERVICE_ACCOUNT_JSON": '{"type":"service_account"}',
                "INGESTION_CONTRACT_DOC_ID": "configured-document",
            },
            contract_text="# Ingestion Contract",
            transport=transport,
            notice=notices.append,
        )
        expected = format_document_replacement("# Ingestion Contract", document)
        self.assertEqual(code, 0)
        self.assertEqual(transport.document_id, "configured-document")
        self.assertEqual(transport.payload, expected)
        assert transport.payload is not None
        replacement = transport.payload["requests"]
        self.assertEqual(
            replacement[0]["deleteContentRange"]["range"],
            {"startIndex": 1, "endIndex": 11},
        )
        self.assertEqual(
            replacement[1]["insertText"],
            {"location": {"index": 1}, "text": "# Ingestion Contract\n"},
        )
        self.assertEqual(
            notices, ["Published the ingestion contract to the configured Google Doc."]
        )
        empty = format_document_replacement("Hello", {"body": {"content": [{"endIndex": 2}]}})
        self.assertEqual(len(empty["requests"]), 1)
        self.assertIn("insertText", empty["requests"][0])


class SyncWorkflowContractTests(unittest.TestCase):
    def test_workflow_reads_secrets_and_skips_git_writes(self) -> None:
        text = _WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch", text)
        self.assertIn("branches: [main]", text)
        for path_filter in _PATH_FILTERS:
            self.assertIn(path_filter, text)
        for marker in _SECRET_MARKERS:
            self.assertIn(marker, text)
        self.assertIn("google-auth", text)
        self.assertIn("google-api-python-client", text)
        self.assertIn(
            "PYTHONPATH=src PYTHONUTF8=1 python -m adapters.ingest --export-contract", text
        )
        self.assertIn("PYTHONPATH=src PYTHONUTF8=1 python -m adapters.ingest_parts.gdoc_sync", text)
        self.assertIn("contents: read", text)
        self.assertNotIn("git commit", text)
        self.assertNotIn("git push", text)
        for leaked in ("@gmail.com", "AIza", "BEGIN PRIVATE KEY"):
            self.assertNotIn(leaked, text)


if __name__ == "__main__":
    unittest.main()
