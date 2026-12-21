"""Card-to-catalog entry attribution and PR diff verification for Hopper triage."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from adapters.ingest_parts.sanitizer import extract_batch_candidates
from adapters.ingest_parts.specs import SUPPORTED_INGEST_ENTITIES

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_MIN_TOKEN_LEN = 2
_GENERIC_TOKENS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "by",
        "catalog",
        "for",
        "from",
        "idea",
        "in",
        "local",
        "model",
        "mprovenai",
        "of",
        "on",
        "or",
        "planned",
        "protocol",
        "repo",
        "role",
        "skill",
        "src",
        "the",
        "to",
        "tool",
        "with",
    }
)


def _tokens(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(text.lower())
        if len(tok) >= _MIN_TOKEN_LEN and tok not in _GENERIC_TOKENS
    }


def extract_batch_entries(batch: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return normalized ``(entity_type, entry_id, entry)`` records present in ``batch``."""
    if not isinstance(batch, Mapping):
        return []
    extracted, _rejected = extract_batch_candidates(batch)
    entries: list[dict[str, Any]] = []
    for item in extracted:
        etype = str(item.get("entity_type") or "")
        raw = item.get("raw_entry")
        spec = SUPPORTED_INGEST_ENTITIES.get(etype)
        if spec is None or not isinstance(raw, Mapping):
            continue
        entry_id = str(raw.get(spec.id_field) or "").strip()
        if entry_id:
            entries.append({"entity_type": etype, "entry_id": entry_id, "entry": dict(raw)})
    return entries


def _entry_tokens(record: Mapping[str, Any]) -> set[str]:
    entry = record.get("entry")
    if not isinstance(entry, Mapping):
        return set()
    parts = [
        str(record.get("entry_id") or ""),
        str(entry.get("role_name") or ""),
        str(entry.get("category") or ""),
        str(entry.get("description") or ""),
        str(entry.get("purpose") or ""),
        str(entry.get("upstream_model") or ""),
    ]
    return _tokens(" ".join(parts))


def _row_text(row: Mapping[str, Any]) -> str:
    return " ".join(
        str(row.get(key) or "") for key in ("title", "raw_text", "rationale", "item_id")
    )


def _entry_in_diff(entry_id: str, diff_text: str | None) -> bool:
    return True if diff_text is None or not diff_text.strip() else entry_id in diff_text


def _best_entry_for_row(
    row: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]], used_ids: set[str]
) -> str | None:
    title_toks = _tokens(str(row.get("title") or ""))
    all_toks = _tokens(_row_text(row))
    best_score, best_id = 0, None
    for cand in candidates:
        entry_id = str(cand["entry_id"])
        if entry_id in used_ids:
            continue
        id_toks, entry_toks = _tokens(entry_id), _entry_tokens(cand)
        score = (
            3 * len(title_toks & id_toks)
            + 2 * len(title_toks & entry_toks)
            + len(all_toks & id_toks)
        )
        if score > best_score:
            best_score, best_id = score, entry_id
    return best_id


def _filter_written_entries(
    batch: Mapping[str, Any] | None,
    accepted_ids: Collection[str] | None,
    diff_text: str | None,
) -> list[dict[str, Any]]:
    allowed = (
        {str(eid).strip() for eid in accepted_ids if str(eid).strip()}
        if accepted_ids is not None
        else None
    )
    return [
        rec
        for rec in extract_batch_entries(batch)
        if (allowed is None or rec["entry_id"] in allowed)
        and _entry_in_diff(rec["entry_id"], diff_text)
    ]


def _match_catalog_rows(
    catalog_rows: Sequence[Mapping[str, Any]], entries: Sequence[Mapping[str, Any]]
) -> dict[str, str]:
    matched_by_title: dict[str, str] = {}
    used_ids: set[str] = set()
    for row in catalog_rows:
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        matched = _best_entry_for_row(row, entries, used_ids)
        if matched is not None:
            matched_by_title[title] = matched
            used_ids.add(matched)
    if not matched_by_title and len(catalog_rows) == 1 and len(entries) == 1:
        sole_title = str(catalog_rows[0].get("title") or "").strip()
        if sole_title:
            matched_by_title[sole_title] = entries[0]["entry_id"]
    return matched_by_title


def attribute_written_cards(
    rows: Sequence[Mapping[str, Any]],
    batch: Mapping[str, Any] | None,
    *,
    accepted_ids: Collection[str] | None = None,
    diff_text: str | None = None,
) -> dict[str, Any]:
    """Match classified catalog rows strictly to entries written in the PR diff."""
    catalog_rows = [
        row
        for row in rows
        if isinstance(row, Mapping) and str(row.get("bucket") or "").strip() == "mprovenai_catalog"
    ]
    entries = _filter_written_entries(batch, accepted_ids, diff_text)
    matched_by_title = _match_catalog_rows(catalog_rows, entries)
    titles = [t for row in catalog_rows if (t := str(row.get("title") or "").strip())]
    written_titles = [t for t in titles if t in matched_by_title]
    omitted_titles = [t for t in titles if t not in matched_by_title]
    return {
        "matched_by_title": matched_by_title,
        "written_titles": written_titles,
        "omitted_titles": omitted_titles,
        "written_entry_ids": [rec["entry_id"] for rec in entries],
    }


__all__ = ["attribute_written_cards", "extract_batch_entries"]
