"""Deterministic stdlib duplicate and near-duplicate checker for catalog ingestion."""

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.ingest_parts.specs import (
    DEDUP_STOPWORDS,
    SUPPORTED_INGEST_ENTITIES,
    EntityCatalogSpec,
)

# safety-invariant: deterministic near-duplicate catalog ingestion guard
DEFAULT_NEAR_DUPLICATE_THRESHOLD: float = 0.82
# safety-invariant: deterministic similarity warning guard
DEFAULT_SIMILARITY_WARNING_THRESHOLD: float = 0.65

_MIN_TOKEN_LEN = 2
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_label(value: str) -> str:
    """Normalize an identifier, title, or name into a lowercase space-separated form."""
    return _NON_ALNUM_RE.sub(" ", value.strip().lower()).strip()


def tokenize_text(text: str) -> frozenset[str]:
    """Extract normalized alphanumeric tokens, filtering short filler stopwords."""
    raw_tokens = _TOKEN_RE.findall(text.lower())
    filtered = frozenset(
        tok for tok in raw_tokens if len(tok) >= _MIN_TOKEN_LEN and tok not in DEDUP_STOPWORDS
    )
    return filtered or frozenset(raw_tokens)


def _flatten_fields(entry: Mapping[str, Any], field_names: Sequence[str]) -> str:
    """Join string and list-of-string metadata fields into one normalized comparison string."""
    parts: list[str] = []
    for name in field_names:
        val = entry.get(name)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
        elif isinstance(val, Sequence) and not isinstance(val, str | bytes):
            parts.extend(str(item).strip() for item in val if str(item).strip())
    return " ".join(parts).lower()


def _extract_title_labels(spec: EntityCatalogSpec, entry: Mapping[str, Any]) -> set[str]:
    """Return normalized title and name labels declared on ``entry``."""
    return {
        normalize_label(raw)
        for name in (*spec.title_fields, "title", "name")
        if isinstance(raw := entry.get(name), str) and normalize_label(raw)
    }


def _blended_similarity(left_text: str, right_text: str) -> float:
    """Blend ``difflib.SequenceMatcher`` ratio and normalized token Jaccard overlap."""
    if not left_text or not right_text:
        return 0.0
    seq_ratio = difflib.SequenceMatcher(None, left_text, right_text).ratio()
    left_tokens, right_tokens = tokenize_text(left_text), tokenize_text(right_text)
    union = left_tokens | right_tokens
    jaccard = len(left_tokens & right_tokens) / len(union) if union else 0.0
    return 0.5 * seq_ratio + 0.5 * jaccard


def compute_entry_similarity(
    entity_type: str, left: Mapping[str, Any], right: Mapping[str, Any]
) -> float:
    """Compute a deterministic similarity score in ``[0.0, 1.0]`` between two entries."""
    spec = SUPPORTED_INGEST_ENTITIES.get(entity_type)
    if spec is None:
        return 0.0
    core_score = _blended_similarity(
        _flatten_fields(left, spec.core_text_fields),
        _flatten_fields(right, spec.core_text_fields),
    )
    all_fields = (*spec.core_text_fields, *spec.extra_text_fields)
    full_score = _blended_similarity(
        _flatten_fields(left, all_fields), _flatten_fields(right, all_fields)
    )
    return round(max(core_score, full_score), 4)


def _entry_id(spec: EntityCatalogSpec, entry: Mapping[str, Any]) -> str:
    """Return stripped identifier string for ``entry``."""
    raw = entry.get(spec.id_field)
    return raw.strip() if isinstance(raw, str) and raw.strip() else ""


def _outcome(blocked: bool, reason: str | None, match_type: str, **meta: Any) -> dict[str, Any]:
    """Construct one consistent duplicate-check result mapping."""
    base: dict[str, Any] = {
        "blocked": blocked,
        "reason": reason,
        "match_type": match_type,
        "matched_id": None,
        "matched_origin": None,
        "similarity": 0.0,
        "warning": None,
    }
    return {**base, **meta}


def _check_exact_duplicates(
    spec: EntityCatalogSpec,
    candidate_entry: Mapping[str, Any],
    peers: Sequence[tuple[str, Mapping[str, Any]]],
) -> dict[str, Any] | None:
    """Block exact ID duplicates and exact normalized title/name duplicates."""
    cand_id = _entry_id(spec, candidate_entry)
    cand_lower = cand_id.lower()
    cand_labels = _extract_title_labels(spec, candidate_entry)
    for origin, peer in peers:
        peer_id = _entry_id(spec, peer)
        if cand_lower and peer_id and cand_lower == peer_id.lower():
            msg = f"Exact duplicate ID {cand_id!r} already present in {origin} ({peer_id!r})."
            return _outcome(
                True, msg, "exact_id", matched_id=peer_id, matched_origin=origin, similarity=1.0
            )
        if shared := sorted(cand_labels & _extract_title_labels(spec, peer)):
            target = peer_id or shared[0]
            msg = (
                f"Exact duplicate normalized name {shared[0]!r} matches {origin} entry {target!r}."
            )
            return _outcome(
                True, msg, "exact_name", matched_id=target, matched_origin=origin, similarity=1.0
            )
    return None


def _closest_peer_match(
    spec: EntityCatalogSpec,
    candidate_entry: Mapping[str, Any],
    peers: Sequence[tuple[str, Mapping[str, Any]]],
) -> tuple[float, str | None, str | None]:
    """Return ``(best_score, best_id, best_origin)`` deterministically across all peers."""
    best_score, best_id, best_origin = 0.0, None, None
    for origin, peer in peers:
        score = compute_entry_similarity(spec.entity_type, candidate_entry, peer)
        peer_id = _entry_id(spec, peer) or "<unnamed>"
        if score > best_score or (
            score == best_score
            and best_id is not None
            and (origin, peer_id) < (best_origin or "", best_id)
        ):
            best_score, best_id, best_origin = score, peer_id, origin
    return best_score, best_id, best_origin


def check_candidate_duplicates(  # noqa: PLR0913
    entity_type: str,
    candidate_entry: Mapping[str, Any],
    existing_entries: Sequence[Mapping[str, Any]],
    *,
    batch_entries: Sequence[Mapping[str, Any]] = (),
    near_duplicate_threshold: float = DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    warning_threshold: float = DEFAULT_SIMILARITY_WARNING_THRESHOLD,
) -> dict[str, Any]:
    """Check one candidate against existing catalog entries and earlier batch entries."""
    if not (0.0 < near_duplicate_threshold <= 1.0) or not (0.0 < warning_threshold <= 1.0):
        raise ValueError("Similarity thresholds must lie within (0.0, 1.0].")
    block_thresh = float(near_duplicate_threshold)
    warn_thresh = float(min(warning_threshold, near_duplicate_threshold))
    spec = SUPPORTED_INGEST_ENTITIES.get(entity_type)
    if spec is None:
        return _outcome(True, f"Unsupported entity type {entity_type!r}.", "unsupported")

    peers: list[tuple[str, Mapping[str, Any]]] = [
        *[("existing catalog", item) for item in existing_entries if isinstance(item, Mapping)],
        *[("current batch", item) for item in batch_entries if isinstance(item, Mapping)],
    ]
    if exact := _check_exact_duplicates(spec, candidate_entry, peers):
        return exact

    best_score, best_id, best_origin = _closest_peer_match(spec, candidate_entry, peers)
    if best_id and best_origin and best_score >= block_thresh:
        msg = (
            f"Near-duplicate of {best_origin} entry {best_id!r} "
            f"(similarity {best_score:.2f} >= threshold {block_thresh:.2f})."
        )
        return _outcome(
            True,
            msg,
            "near_duplicate",
            matched_id=best_id,
            matched_origin=best_origin,
            similarity=best_score,
        )

    warning = (
        {
            "entity_type": entity_type,
            "candidate_id": _entry_id(spec, candidate_entry) or "<unnamed>",
            "matched_id": best_id,
            "matched_origin": best_origin,
            "similarity": best_score,
            "threshold": block_thresh,
            "warning_threshold": warn_thresh,
            "message": (
                f"Moderate overlap with {best_origin} entry {best_id!r} "
                f"(similarity {best_score:.2f}); review ahead of promotion."
            ),
        }
        if best_id and best_origin and best_score >= warn_thresh
        else None
    )
    return _outcome(
        False,
        None,
        "none",
        matched_id=best_id,
        matched_origin=best_origin,
        similarity=best_score,
        warning=warning,
    )
