"""Failure tallies for catalog-driven model-health maintenance."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CHRONIC_FAILURE_IDS: tuple[str, ...] = (
    "billing_required",
    "model_unavailable",
    "provider_timeout",
)


def _nonneg_int(value: Any) -> int:
    """Return a non-negative integer, or zero when ``value`` is not a count."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _read_object(path: Path) -> dict[str, Any]:
    """Load a JSON object, returning an empty object when the file is absent."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(payload) if isinstance(payload, Mapping) else {}


def _empty_counts() -> dict[str, int]:
    """Return a zero tally for each chronic failure id."""
    return dict.fromkeys(CHRONIC_FAILURE_IDS, 0)


def _tally_blob(blob: Mapping[str, Any]) -> dict[str, int]:
    """Count chronic failure ids recorded on one slot blob."""
    counts = _empty_counts()
    raw_counts = blob.get("failure_counts")
    if isinstance(raw_counts, Mapping):
        for failure_id in CHRONIC_FAILURE_IDS:
            counts[failure_id] += _nonneg_int(raw_counts.get(failure_id))
    for failure_id in CHRONIC_FAILURE_IDS:
        counts[failure_id] += _nonneg_int(blob.get(f"{failure_id}_hits"))
        counts[failure_id] += _nonneg_int(blob.get(f"{failure_id}_count"))
    listed = blob.get("failure_ids")
    if isinstance(listed, list):
        for item in listed:
            if isinstance(item, str) and item in counts:
                counts[item] += 1
    reason = blob.get("failure_reason", blob.get("failure_id"))
    if isinstance(reason, str) and reason in counts:
        counts[reason] += 1
    return counts


def _cooldown_tally(blob: Mapping[str, Any]) -> dict[str, int]:
    """Count a slot cooldown, using pressure when the record omits a failure id."""
    explicit = _tally_blob(blob)
    if any(explicit.values()):
        return explicit
    pressure = _nonneg_int(blob.get("pressure_count"))
    if pressure <= 0:
        return explicit
    counts = _empty_counts()
    counts["model_unavailable"] = pressure
    return counts


def _add_counts(totals: dict[str, dict[str, int]], slot_id: str, extra: Mapping[str, int]) -> None:
    """Add ``extra`` into the running tally for ``slot_id``."""
    slot = totals.setdefault(slot_id, _empty_counts())
    for failure_id, count in extra.items():
        if failure_id in slot:
            slot[failure_id] += int(count)


def _known_slot(key: str, known: set[str]) -> str | None:
    """Match a feedback or cooldown key to a catalog model id."""
    if key in known:
        return key
    tail = key.rsplit("|", 1)[-1]
    if tail in known:
        return tail
    return None


def _absorb_named_rows(
    totals: dict[str, dict[str, int]],
    rows: Any,
    known: set[str],
) -> None:
    """Absorb a list of objects that carry ``model_id``."""
    if not isinstance(rows, list):
        return
    for item in rows:
        if not isinstance(item, Mapping):
            continue
        model_id = item.get("model_id")
        if isinstance(model_id, str) and model_id in known:
            _add_counts(totals, model_id, _tally_blob(item))


def _slot_from_outcome(key: str, value: Mapping[str, Any], known: set[str]) -> str | None:
    """Resolve one routing-feedback outcome to a catalog model id."""
    slot_id = _known_slot(key, known)
    if slot_id is not None:
        return slot_id
    raw_id = value.get("model_id")
    if isinstance(raw_id, str) and raw_id in known:
        return raw_id
    return None


def _absorb_outcomes(
    totals: dict[str, dict[str, int]],
    routing_feedback: Mapping[str, Any],
    known_ids: set[str],
) -> set[str]:
    """Absorb ``slot_outcomes`` and return the model ids that were counted."""
    seen: set[str] = set()
    outcomes = routing_feedback.get("slot_outcomes")
    if not isinstance(outcomes, Mapping):
        return seen
    for key, value in outcomes.items():
        if not isinstance(value, Mapping):
            continue
        slot_id = _slot_from_outcome(str(key), value, known_ids)
        if slot_id is None:
            continue
        _add_counts(totals, slot_id, _tally_blob(value))
        seen.add(slot_id)
    return seen


def _absorb_cooldowns(
    totals: dict[str, dict[str, int]],
    quota_state: Mapping[str, Any],
    known_ids: set[str],
) -> None:
    """Absorb per-slot cooldown pressure from quota state."""
    cooldowns = quota_state.get("slot_cooldowns")
    if not isinstance(cooldowns, Mapping):
        return
    for key, value in cooldowns.items():
        if not isinstance(value, Mapping):
            continue
        slot_id = _known_slot(str(key), known_ids)
        if slot_id is not None:
            _add_counts(totals, slot_id, _cooldown_tally(value))


def collect_failure_counts(
    quota_state: Mapping[str, Any],
    routing_feedback: Mapping[str, Any],
    known_ids: set[str],
) -> dict[str, dict[str, int]]:
    """Tally chronic failures from quota state and routing feedback."""
    totals: dict[str, dict[str, int]] = {}
    seen = _absorb_outcomes(totals, routing_feedback, known_ids)
    usage = routing_feedback.get("observed_usage")
    if isinstance(usage, Mapping):
        rows = usage.get("models")
        if isinstance(rows, list):
            fresh = [row for row in rows if not _row_already_seen(row, seen)]
            _absorb_named_rows(totals, fresh, known_ids)
    _absorb_cooldowns(totals, quota_state, known_ids)
    return totals


def _row_already_seen(row: Any, seen: set[str]) -> bool:
    """Return True when a usage row repeats a slot already counted from outcomes."""
    if not isinstance(row, Mapping):
        return False
    model_id = row.get("model_id")
    return isinstance(model_id, str) and model_id in seen
