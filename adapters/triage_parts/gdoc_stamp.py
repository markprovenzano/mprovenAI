"""Append concise triage outcome lines under hopper sections."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.gdoc_sync import build_docs_transport, document_body_end_index

from .gdoc_reader import paragraph_plain_text, resolve_hopper_settings

_STAMP = "[Triage:"
_PULL_NUMBER = re.compile(r"/pull/(\d+)")
Notice = Callable[[str], None]
STAMP_SKIP = "Hopper stamp is waiting on Docs credentials."


_EXTERNAL_LANE_STAMPS = {
    "outbound_artifact": "[Triage: outbound-artifact]",
    "outbound_product": "[Triage: outbound-product]",
}


def stamp_label(bucket: str, pr_url: str, pipeline_lane: str = "") -> str:
    """Return the one-line outcome stamp for a classified idea."""
    if bucket == "mprovenai_catalog":
        number = _pull_number(pr_url)
        if number:
            return f"[Triage: PR #{number}]"
        return f"[Triage: {pr_url}]" if pr_url else "[Triage: catalog]"
    if bucket == "mprovenai_roadmap":
        return "[Triage: roadmap]"
    if bucket == "external_ideas":
        return _EXTERNAL_LANE_STAMPS.get(pipeline_lane, "[Triage: external]")
    return "[Triage: skipped]"


def labels_for_rows(rows: Sequence[Mapping[str, Any]], pr_url: str) -> dict[str, str]:
    """Map processed section titles to outcome stamps."""
    labels: dict[str, str] = {}
    for row in rows:
        title = str(row.get("title") or "").strip()
        if title:
            labels[title] = stamp_label(
                str(row.get("bucket") or ""),
                pr_url,
                str(row.get("pipeline_lane") or ""),
            )
    return labels


def build_stamp_requests(
    document: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    pr_url: str,
) -> dict[str, Any]:
    """Build a Docs ``batchUpdate`` body that inserts one stamp under each matched heading."""
    labels = labels_for_rows(rows, pr_url)
    inserts = _inserts_for_document(document, labels)
    inserts.sort(key=lambda item: item[0], reverse=True)
    requests = [
        {"insertText": {"location": {"index": index}, "text": f"{label}\n"}}
        for index, label in inserts
    ]
    return {"requests": requests}


def stamp_hopper_document(  # noqa: PLR0913, PLR0917
    environ: Mapping[str, str],
    workspace: Path,
    rows: Sequence[Mapping[str, Any]],
    pr_url: str,
    notice: Notice = print,
    transport: Any | None = None,
) -> str:
    """Stamp the hopper doc, or return quietly when write credentials are absent."""
    settings = resolve_hopper_settings(environ, workspace)
    if settings is None:
        notice(STAMP_SKIP)
        return ""
    credentials, document_id = settings
    try:
        client = transport if transport is not None else build_docs_transport(credentials)
        document = client.fetch_document(document_id)
        payload = build_stamp_requests(
            document if isinstance(document, Mapping) else {},
            rows,
            pr_url,
        )
        if not payload["requests"]:
            notice("Hopper stamp found the processed sections already marked.")
            return ""
        client.apply_update(document_id, payload)
    except (RuntimeError, ValueError, OSError) as exc:
        notice(_safe_notice(exc))
        return ""
    notice("Stamped triage outcomes on the hopper document.")
    return "stamped"


def _inserts_for_document(
    document: Mapping[str, Any],
    labels: Mapping[str, str],
) -> list[tuple[int, str]]:
    """Return ``(index, label)`` pairs for headings that still need a stamp."""
    blocks = _blocks(document)
    inserts: list[tuple[int, str]] = []
    for index, block in enumerate(blocks):
        title, is_heading = paragraph_plain_text(block)
        label = labels.get(title, "")
        if not is_heading or not label:
            continue
        if _next_text(blocks, index).startswith(_STAMP):
            continue
        end_index = block.get("endIndex")
        if isinstance(end_index, int):
            inserts.append((_safe_index(end_index, document), label))
    return inserts


def _blocks(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return the document body blocks."""
    body = document.get("body")
    content = body.get("content") if isinstance(body, Mapping) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, Mapping)]


def _next_text(blocks: Sequence[Mapping[str, Any]], index: int) -> str:
    """Return the following paragraph text when one exists."""
    if index + 1 >= len(blocks):
        return ""
    text, _is_heading = paragraph_plain_text(blocks[index + 1])
    return text


def _safe_index(index: int, document: Mapping[str, Any]) -> int:
    """Keep an insert index inside the Docs body range."""
    end = document_body_end_index(document)
    if index >= end:
        return max(1, end - 1)
    return max(1, index)


def _pull_number(pr_url: str) -> str:
    """Return the pull-request number from a GitHub URL."""
    match = _PULL_NUMBER.search(pr_url)
    return match.group(1) if match else ""


def _safe_notice(exc: Exception) -> str:
    """Return a stamp notice that leaves credential material out of the log."""
    text = str(exc)
    leaked = ("PRIVATE KEY", "private_key", "BEGIN ")
    if any(marker in text for marker in leaked):
        return f"Hopper stamp is waiting on a Docs update ({type(exc).__name__})."
    return f"Hopper stamp is waiting on a Docs update. {text}"
