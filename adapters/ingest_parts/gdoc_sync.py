"""Publish ``docs/INGESTION_CONTRACT.md`` to a Google Doc from environment secrets.

Credentials and the document id come from ``GOOGLE_SERVICE_ACCOUNT_JSON`` and
``INGESTION_CONTRACT_DOC_ID``. When either value is absent the command prints a
plain-English notice and exits 0 so unconfigured repositories finish cleanly.
"""

from __future__ import annotations

import importlib
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

CREDENTIALS_ENV = "GOOGLE_SERVICE_ACCOUNT_JSON"
DOCUMENT_ENV = "INGESTION_CONTRACT_DOC_ID"
DOCUMENTS_SCOPE = "https://www.googleapis.com/auth/documents"
CONTRACT_RELATIVE_PATH = Path("docs/INGESTION_CONTRACT.md")
SKIP_NOTICE = (
    "Ingestion contract sync skipped. Set GitHub secrets GOOGLE_SERVICE_ACCOUNT_JSON and "
    "INGESTION_CONTRACT_DOC_ID to publish docs/INGESTION_CONTRACT.md."
)
_DOC_START_INDEX = 1
_MIN_REPLACED_END_INDEX = 2

Notice = Callable[[str], None]


def sync_settings(environ: Mapping[str, str]) -> tuple[str, str] | None:
    """Return ``(credentials_json, document_id)`` when both secrets are present."""
    credentials = environ.get(CREDENTIALS_ENV, "").strip()
    document_id = environ.get(DOCUMENT_ENV, "").strip()
    if credentials and document_id:
        return credentials, document_id
    return None


def document_body_end_index(document: Mapping[str, Any]) -> int:
    """Return the Docs API end index for the document body, defaulting to the start."""
    body = document.get("body")
    content = body.get("content") if isinstance(body, Mapping) else None
    if not isinstance(content, list) or not content:
        return _DOC_START_INDEX
    last = content[-1]
    end_index = last.get("endIndex") if isinstance(last, Mapping) else None
    if isinstance(end_index, int) and end_index >= _DOC_START_INDEX:
        return end_index
    return _DOC_START_INDEX


def format_document_replacement(markdown: str, document: Mapping[str, Any]) -> dict[str, Any]:
    """Build a Docs API ``batchUpdate`` body that replaces the document text."""
    text = markdown if markdown.endswith("\n") else f"{markdown}\n"
    requests: list[dict[str, Any]] = []
    end_index = document_body_end_index(document)
    if end_index > _MIN_REPLACED_END_INDEX:
        requests.append(
            {
                "deleteContentRange": {
                    "range": {
                        "startIndex": _DOC_START_INDEX,
                        "endIndex": end_index - _DOC_START_INDEX,
                    }
                }
            }
        )
    requests.append({"insertText": {"location": {"index": _DOC_START_INDEX}, "text": text}})
    return {"requests": requests}


def _parse_service_account(credentials_json: str) -> dict[str, Any]:
    """Parse service-account JSON without echoing the raw secret in the error."""
    try:
        payload = json.loads(credentials_json)
    except json.JSONDecodeError:
        raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON must be a JSON object.") from None
    if not isinstance(payload, dict):
        raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON must be a JSON object.")
    return payload


def _load_google_modules() -> tuple[Any, Any]:
    """Import the CI-only Google auth and Docs client modules."""
    try:
        oauth: Any = importlib.import_module("google.oauth2.service_account")
        discovery: Any = importlib.import_module("googleapiclient.discovery")
    except ModuleNotFoundError:
        raise RuntimeError(
            "Google Docs client packages are absent. Install google-auth and "
            "google-api-python-client in the workflow step."
        ) from None
    return oauth, discovery


def build_docs_transport(credentials_json: str) -> Any:
    """Build a small Docs client from a service-account JSON secret."""
    info = _parse_service_account(credentials_json)
    oauth, discovery = _load_google_modules()
    credentials = oauth.Credentials.from_service_account_info(info, scopes=[DOCUMENTS_SCOPE])
    service = discovery.build("docs", "v1", credentials=credentials, cache_discovery=False)

    def fetch_document(document_id: str) -> Mapping[str, Any]:
        document = service.documents().get(documentId=document_id).execute()
        if not isinstance(document, Mapping):
            raise RuntimeError("Google Docs returned an unexpected document payload.")
        return document

    def apply_update(document_id: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        updated = service.documents().batchUpdate(documentId=document_id, body=dict(body)).execute()
        return updated if isinstance(updated, Mapping) else {}

    return SimpleNamespace(fetch_document=fetch_document, apply_update=apply_update)


def _read_contract(contract_text: str | None, contract_path: Path | None) -> str:
    """Return explicit contract text or the markdown file at ``contract_path``."""
    if contract_text is not None:
        return contract_text
    path = contract_path or CONTRACT_RELATIVE_PATH
    return path.read_text(encoding="utf-8")


def _failure_notice(exc: Exception) -> str:
    """Return a plain-English failure line that keeps secret material out of the log."""
    text = str(exc)
    leaked = ("PRIVATE KEY", "private_key", "BEGIN ")
    if isinstance(exc, ValueError | RuntimeError | OSError) and not any(
        marker in text for marker in leaked
    ):
        return text
    return f"Ingestion contract sync paused ({type(exc).__name__})."


def sync_ingestion_contract(
    *,
    environ: Mapping[str, str] | None = None,
    contract_text: str | None = None,
    contract_path: Path | None = None,
    transport: Any | None = None,
    notice: Notice = print,
) -> int:
    """Replace the configured Google Doc body, or exit 0 when secrets are absent."""
    settings = sync_settings(os.environ if environ is None else environ)
    if settings is None:
        notice(SKIP_NOTICE)
        return 0
    credentials, document_id = settings
    try:
        text = _read_contract(contract_text, contract_path)
        client = transport if transport is not None else build_docs_transport(credentials)
        document = client.fetch_document(document_id)
        payload = format_document_replacement(
            text, document if isinstance(document, Mapping) else {}
        )
        client.apply_update(document_id, payload)
    except Exception as exc:
        notice(_failure_notice(exc))
        return 1
    notice("Published the ingestion contract to the configured Google Doc.")
    return 0


def main() -> int:
    """Entrypoint for ``python -m adapters.ingest_parts.gdoc_sync``."""
    return sync_ingestion_contract()


if __name__ == "__main__":
    raise SystemExit(main())
