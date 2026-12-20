"""Google Doc reader for the idea hopper.

Uses the same service-account pattern as the ingestion-contract publisher.
Settings come from the environment first, then from gitignored
``ledger/hopper_config.json``. When credentials or the document id are absent,
the reader returns an empty list and prints a short notice.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from adapters.ingest_parts.gdoc_sync import build_docs_transport

from .items import IntakeItem, make_item
from .text_split import split_markdown

CREDENTIALS_ENV = "GOOGLE_SERVICE_ACCOUNT_JSON"
CREDENTIALS_FILE_ENV = "GOOGLE_SERVICE_ACCOUNT_FILE"
DOCUMENT_ENV = "IDEA_HOPPER_DOC_ID"
CONFIG_RELATIVE = Path("ledger/hopper_config.json")
SKIP_NOTICE = (
    "Idea hopper read is waiting on IDEA_HOPPER_DOC_ID and a service account "
    "(GOOGLE_SERVICE_ACCOUNT_JSON, GOOGLE_SERVICE_ACCOUNT_FILE, or ledger/hopper_config.json)."
)
Notice = Callable[[str], None]


def load_hopper_config(path: Path) -> dict[str, str]:
    """Return the document id and service-account path stored in the local config."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    found: dict[str, str] = {}
    document_id = str(payload.get("document_id") or "").strip()
    key_file = str(payload.get("service_account_file") or "").strip()
    if document_id:
        found["document_id"] = document_id
    if key_file:
        found["service_account_file"] = key_file
    return found


def resolve_hopper_settings(
    environ: Mapping[str, str],
    workspace: Path = Path("."),
) -> tuple[str, str] | None:
    """Return ``(credentials_json, document_id)`` from the environment, then local config."""
    config = load_hopper_config(Path(workspace) / CONFIG_RELATIVE)
    document_id = str(environ.get(DOCUMENT_ENV, "")).strip() or config.get("document_id", "")
    inline = str(environ.get(CREDENTIALS_ENV, "")).strip()
    file_path = str(environ.get(CREDENTIALS_FILE_ENV, "")).strip()
    if not file_path:
        file_path = config.get("service_account_file", "")
    credentials = inline or _read_credentials_file(file_path)
    if credentials and document_id:
        return credentials, document_id
    return None


def _read_credentials_file(file_path: str) -> str:
    """Return the service-account JSON at ``file_path`` when the file is readable."""
    if not file_path.strip():
        return ""
    try:
        return Path(file_path).expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def document_plain_text(document: Mapping[str, Any]) -> str:
    """Flatten a Docs API document into text, marking headings for later splits."""
    body = document.get("body")
    content = body.get("content") if isinstance(body, Mapping) else None
    if not isinstance(content, list):
        return ""
    return "".join(_block_text(block) for block in content if isinstance(block, Mapping))


_TITLE_STYLES = frozenset({"TITLE", "SUBTITLE"})
_CARD_HEADINGS = frozenset({"HEADING_1", "HEADING_2"})
_TITLE_HEADING_LEVEL = 1
_CARD_HEADING_LEVEL = 2
_SUB_HEADING_MIN_LEVEL = 3


def _heading_level(block: Mapping[str, Any]) -> tuple[str, int]:
    """Return ``(text, heading_level)`` where level is 0 for normal paragraphs."""
    paragraph = block.get("paragraph")
    if not isinstance(paragraph, Mapping):
        return "", 0
    text = _element_text(paragraph.get("elements")).strip()
    style = paragraph.get("paragraphStyle")
    named = style.get("namedStyleType") if isinstance(style, Mapping) else ""
    if not (isinstance(named, str) and bool(text)):
        return text, 0
    if named in _TITLE_STYLES:
        return text, _TITLE_HEADING_LEVEL
    if not named.startswith("HEADING"):
        return text, 0
    if named in _CARD_HEADINGS:
        return text, _CARD_HEADING_LEVEL
    return text, _SUB_HEADING_MIN_LEVEL


def paragraph_plain_text(block: Mapping[str, Any]) -> tuple[str, bool]:
    """Return ``(text, is_card_heading)`` for one Docs body block."""
    text, level = _heading_level(block)
    return text, level == _CARD_HEADING_LEVEL


def _block_text(block: Mapping[str, Any]) -> str:
    """Render one Docs body block, keeping subheadings nested inside card sections."""
    text, level = _heading_level(block)
    if not text:
        return _raw_paragraph_text(block)
    if level == _TITLE_HEADING_LEVEL:
        return f"# {text}\n"
    if level == _CARD_HEADING_LEVEL:
        return f"## {text}\n"
    if level >= _SUB_HEADING_MIN_LEVEL:
        return f"### {text}\n"
    return f"{text}\n"


def _raw_paragraph_text(block: Mapping[str, Any]) -> str:
    """Return the unstripped paragraph text, including its trailing newline."""
    paragraph = block.get("paragraph")
    if not isinstance(paragraph, Mapping):
        return ""
    return _element_text(paragraph.get("elements"))


def _element_text(elements: Any) -> str:
    """Join text runs inside one paragraph."""
    if not isinstance(elements, list):
        return ""
    parts: list[str] = []
    for element in elements:
        if not isinstance(element, Mapping):
            continue
        run = element.get("textRun")
        content = run.get("content") if isinstance(run, Mapping) else None
        if isinstance(content, str):
            parts.append(content)
    return "".join(parts)


def fetch_hopper_text(credentials_json: str, document_id: str) -> str:
    """Download the hopper document and return plain text."""
    transport = build_docs_transport(credentials_json)
    document = transport.fetch_document(document_id)
    return document_plain_text(document)


def items_from_hopper_text(text: str, document_id: str) -> list[IntakeItem]:
    """Turn hopper plain text into intake items, skipping titles and stamped sections."""
    sections = split_markdown(text, "idea hopper")
    items: list[IntakeItem] = []
    count = len(sections)
    for index, (title, body) in enumerate(sections):
        if not body.strip():
            continue
        ref = document_id if count <= 1 else f"{document_id}#{index + 1}"
        items.append(make_item(source_type="gdoc", source_ref=ref, title=title, raw_text=body))
    return items


def read_idea_hopper(
    environ: Mapping[str, str],
    notice: Notice = print,
    workspace: Path = Path("."),
) -> list[IntakeItem]:
    """Read the hopper document or return an empty list with a helpful notice."""
    settings = resolve_hopper_settings(environ, workspace)
    if settings is None:
        notice(SKIP_NOTICE)
        return []
    credentials, document_id = settings
    try:
        text = fetch_hopper_text(credentials, document_id)
    except (RuntimeError, ValueError, OSError) as exc:
        notice(f"Idea hopper read is waiting on a readable Google Doc. {exc}")
        return []
    return items_from_hopper_text(text, document_id)
