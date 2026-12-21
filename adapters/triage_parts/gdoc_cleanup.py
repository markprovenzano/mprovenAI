"""Post-publish Google Doc cleanup that removes published cards from the idea hopper."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.gdoc_sync import build_docs_transport, document_body_end_index

from .gdoc_reader import paragraph_plain_text, resolve_hopper_settings

Notice = Callable[[str], None]
CLEANUP_SKIP = "Hopper cleanup is waiting on Docs credentials."


def published_card_titles(
    rows: Sequence[Mapping[str, Any]],
    *,
    written_titles: Collection[str] | None = None,
) -> set[str]:
    """Return card titles whose catalog entries were actually written to the pull request."""
    allowed = (
        {str(title).strip() for title in written_titles if str(title).strip()}
        if written_titles is not None
        else None
    )
    titles: set[str] = set()
    for row in rows:
        if str(row.get("bucket") or "").strip() != "mprovenai_catalog":
            continue
        if row.get("written_in_pr") is False:
            continue
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        if allowed is not None and title not in allowed:
            continue
        titles.add(title)
    return titles


def _blocks(document: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    body = document.get("body")
    content = body.get("content") if isinstance(body, Mapping) else None
    if not isinstance(content, list):
        return []
    return [block for block in content if isinstance(block, Mapping)]


def _card_heading_positions(blocks: Sequence[Mapping[str, Any]]) -> list[tuple[int, str, int]]:
    """Return ``(block_idx, title, start_index)`` for every card heading in ``blocks``."""
    found: list[tuple[int, str, int]] = []
    for idx, block in enumerate(blocks):
        title, is_heading = paragraph_plain_text(block)
        start = block.get("startIndex")
        if is_heading and title and isinstance(start, int):
            found.append((idx, title, start))
    return found


def build_cleanup_requests(
    document: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    written_titles: Collection[str] | None = None,
) -> dict[str, Any]:
    """Build Docs ``deleteContentRange`` requests removing written published card sections only."""
    targets = published_card_titles(rows, written_titles=written_titles)
    if not targets:
        return {"requests": []}
    blocks = _blocks(document)
    headings = _card_heading_positions(blocks)
    if not headings:
        return {"requests": []}
    body_end = document_body_end_index(document)
    safe_end = max(1, body_end - 1) if body_end > 1 else 1
    ranges: list[tuple[int, int]] = []
    for pos, (_block_idx, title, start_idx) in enumerate(headings):
        if title not in targets:
            continue
        next_start = headings[pos + 1][2] if pos + 1 < len(headings) else safe_end
        end_idx = min(next_start, safe_end)
        if 1 <= start_idx < end_idx:
            ranges.append((start_idx, end_idx))
    ranges.sort(key=lambda pair: pair[0], reverse=True)
    return {
        "requests": [
            {"deleteContentRange": {"range": {"startIndex": start, "endIndex": end}}}
            for start, end in ranges
        ]
    }


def remove_published_hopper_cards(  # noqa: PLR0913, PLR0917
    environ: Mapping[str, str],
    workspace: Path,
    rows: Sequence[Mapping[str, Any]],
    notice: Notice = print,
    transport: Any | None = None,
    *,
    written_titles: Collection[str] | None = None,
) -> str:
    """Remove published catalog cards written to the PR diff, keeping omitted cards intact."""
    if not published_card_titles(rows, written_titles=written_titles):
        return ""
    settings = resolve_hopper_settings(environ, workspace)
    if settings is None:
        notice(CLEANUP_SKIP)
        return ""
    credentials, document_id = settings
    try:
        client = transport if transport is not None else build_docs_transport(credentials)
        document = client.fetch_document(document_id)
        payload = build_cleanup_requests(
            document if isinstance(document, Mapping) else {},
            rows,
            written_titles=written_titles,
        )
        count = len(payload["requests"])
        if count == 0:
            return ""
        client.apply_update(document_id, payload)
    except (RuntimeError, ValueError, OSError) as exc:
        notice(_safe_cleanup_notice(exc))
        return ""
    notice(f"Removed {count} published card(s) from the hopper document.")
    return "removed"


def _safe_cleanup_notice(exc: Exception) -> str:
    """Return a cleanup notice that keeps credential material outside stdout."""
    text = str(exc)
    leaked = ("PRIVATE KEY", "private_key", "BEGIN ")
    if any(marker in text for marker in leaked):
        return f"Hopper cleanup is waiting on a Docs update ({type(exc).__name__})."
    return f"Hopper cleanup is waiting on a Docs update. {text}"
