"""Resumable triage ledger keyed by content hash."""

from __future__ import annotations

import json
import os
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from .items import IntakeItem

LEDGER_RELATIVE = Path("ledger/triage_ledger.json")


def empty_ledger() -> dict[str, Any]:
    """Return a fresh triage ledger document."""
    return {"version": 1, "items": {}}


def load_triage_ledger(path: Path) -> dict[str, Any]:
    """Load a triage ledger, returning an empty document when the file is absent."""
    if not path.is_file():
        return empty_ledger()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty_ledger()
    if not isinstance(payload, dict):
        return empty_ledger()
    items = payload.get("items")
    if not isinstance(items, dict):
        payload["items"] = {}
    payload["version"] = 1
    return payload


def is_published_row(row: Mapping[str, Any]) -> bool:
    """Return True when a triage ledger row was permanently published."""
    if bool(row.get("published")):
        return True
    if str(row.get("pr_url") or "").strip():
        return True
    state = str(row.get("ledger_state") or "").strip().lower()
    status = str(row.get("status") or "").strip().lower()
    return state == "published" or status == "published"


def select_for_run(  # noqa: PLR0913
    items: Sequence[IntakeItem],
    ledger: Mapping[str, Any],
    *,
    reprocess: bool,
    limit: int,
    publish: bool = False,
    reprocess_staged: bool = False,
) -> list[IntakeItem]:
    """Return up to ``limit`` eligible items for dry-run or publish execution."""
    stored = ledger.get("items")
    if not isinstance(stored, dict) or reprocess:
        known: set[str] = set()
    elif publish or reprocess_staged:
        known = {
            digest
            for digest, row in stored.items()
            if isinstance(row, Mapping) and is_published_row(row)
        }
    else:
        known = set(stored)
    pending = [item for item in items if item.content_hash not in known]
    return pending[: max(0, int(limit))]


def remember_rows(
    ledger: dict[str, Any],
    rows: Sequence[Mapping[str, Any]],
    *,
    run_id: str,
    processed_at: str,
    published: bool = False,
) -> dict[str, Any]:
    """Merge processed rows into the ledger keyed by content hash."""
    stored = ledger.setdefault("items", {})
    if not isinstance(stored, dict):
        stored = {}
        ledger["items"] = stored
    for row in rows:
        digest = str(row.get("content_hash") or "")
        if not digest:
            continue
        stored[digest] = {
            "item_id": row.get("item_id", ""),
            "source_type": row.get("source_type", ""),
            "source_ref": row.get("source_ref", ""),
            "title": row.get("title", ""),
            "bucket": row.get("bucket", ""),
            "rationale": row.get("rationale", ""),
            "status": "published" if published else row.get("status", ""),
            "ledger_state": "published" if published else "staged",
            "published": bool(published),
            "run_id": run_id,
            "processed_at": processed_at,
        }
    return ledger


def record_publish_url(
    path: Path,
    run_id: str,
    pr_url: str,
    *,
    published_titles: Collection[str] | None = None,
) -> None:
    """Store the opened pull request URL and mark written catalog rows published."""
    allowed = (
        {str(title).strip() for title in published_titles if str(title).strip()}
        if published_titles is not None
        else None
    )
    ledger = load_triage_ledger(path)
    ledger["latest_pr_url"] = pr_url
    stored = ledger.get("items")
    if isinstance(stored, dict):
        for row in stored.values():
            if not isinstance(row, dict) or str(row.get("run_id") or "") != run_id:
                continue
            is_catalog = str(row.get("bucket") or "").strip() == "mprovenai_catalog"
            title = str(row.get("title") or "").strip()
            if is_catalog and allowed is not None and title not in allowed:
                row["published"] = False
                row["ledger_state"] = "staged"
                row["status"] = "omitted_from_pr"
                continue
            row["pr_url"] = pr_url
            row["published"] = True
            row["ledger_state"] = "published"
            row["status"] = "published"
    save_triage_ledger(path, ledger)


def save_triage_ledger(path: Path, ledger: Mapping[str, Any]) -> None:
    """Atomically replace the triage ledger with ``ledger``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(ledger, indent=2, sort_keys=True) + "\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temporary, path)
