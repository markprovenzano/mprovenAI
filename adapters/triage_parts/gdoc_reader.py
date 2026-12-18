"""Google Doc reader for the idea hopper.

Uses the same service-account pattern as the ingestion-contract publisher.
When credentials, the document id, or the optional Google client packages are
absent, the reader returns an empty list and prints a short notice.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from adapters.ingest_parts.gdoc_sync import build_docs_transport

from .items import IntakeItem, make_item
from .text_split import split_markdown

CREDENTIALS_ENV = "GOOGLE_SERVICE_ACCOUNT_JSON"
DOCUMENT_ENV = "IDEA_HOPPER_DOC_ID"
SKIP_NOTICE = "Idea hopper read is waiting on GOOGLE_SERVICE_ACCOUNT_JSON and IDEA_HOPPER_DOC_ID."
Notice = Callable[[str], None]


def hopper_settings(environ: Mapping[str, str]) -> tuple[str, str] | None:
    """Return ``(credentials_json, document_id)`` when both values are present."""
    credentials = str(environ.get(CREDENTIALS_ENV, "")).strip()
    document_id = str(environ.get(DOCUMENT_ENV, "")).strip()
    if credentials and document_id:
        return credentials, document_id
    return None


def document_plain_text(document: Mapping[str, Any]) -> str:
    """Flatten a Docs API document into text, marking headings for later splits."""
    body = document.get("body")
    content = body.get("content") if isinstance(body, Mapping) else None
    if not isinstance(content, list):
        return ""
    return "".join(_block_text(block) for block in content if isinstance(block, Mapping))


def _block_text(block: Mapping[str, Any]) -> str:
    """Render one Docs body block, prefixing heading paragraphs."""
    paragraph = block.get("paragraph")
    if not isinstance(paragraph, Mapping):
        return ""
    text = _element_text(paragraph.get("elements"))
    style = paragraph.get("paragraphStyle")
    named = style.get("namedStyleType") if isinstance(style, Mapping) else ""
    if isinstance(named, str) and named.startswith("HEADING") and text.strip():
        return f"## {text.strip()}\n"
    return text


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


def read_idea_hopper(environ: Mapping[str, str], notice: Notice = print) -> list[IntakeItem]:
    """Read ``IDEA_HOPPER_DOC_ID`` or return an empty list with a helpful notice."""
    settings = hopper_settings(environ)
    if settings is None:
        notice(SKIP_NOTICE)
        return []
    credentials, document_id = settings
    try:
        text = fetch_hopper_text(credentials, document_id)
    except (RuntimeError, ValueError, OSError) as exc:
        notice(f"Idea hopper read is waiting on a readable Google Doc. {exc}")
        return []
    sections = split_markdown(text, "idea hopper")
    items: list[IntakeItem] = []
    count = len(sections)
    for index, (title, body) in enumerate(sections):
        if not body.strip():
            continue
        ref = document_id if count <= 1 else f"{document_id}#{index + 1}"
        items.append(make_item(source_type="gdoc", source_ref=ref, title=title, raw_text=body))
    return items
