"""Recency-scoped, variant-isolated failure tallies for model-health maintenance."""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.model_health_recency import (
    default_maintain_min_recent_failures,
    default_maintain_recency_window_seconds,
    has_healthy_pass_in_blob,
    is_variant_or_non_chat_row,
    is_within_recency_window,
    iter_recent_trace_outcomes,
    nonneg_int,
    parse_timestamp_epoch,
    partition_pause_eligibility,
    read_json_object,
    row_timestamp,
)

CHRONIC_FAILURE_IDS: tuple[str, ...] = (
    "billing_required",
    "model_unavailable",
    "provider_timeout",
)
_read_object = read_json_object


def _empty_counts() -> dict[str, int]:
    return dict.fromkeys(CHRONIC_FAILURE_IDS, 0)


def _tally_blob(blob: Mapping[str, Any]) -> dict[str, int]:
    counts = _empty_counts()
    raw_counts = blob.get("failure_counts")
    if isinstance(raw_counts, Mapping):
        for failure_id in CHRONIC_FAILURE_IDS:
            counts[failure_id] += nonneg_int(raw_counts.get(failure_id))
    for failure_id in CHRONIC_FAILURE_IDS:
        counts[failure_id] += nonneg_int(blob.get(f"{failure_id}_hits"))
        counts[failure_id] += nonneg_int(blob.get(f"{failure_id}_count"))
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
    explicit = _tally_blob(blob)
    if any(explicit.values()):
        return explicit
    pressure = nonneg_int(blob.get("pressure_count"))
    if pressure <= 0:
        return explicit
    counts = _empty_counts()
    counts["model_unavailable"] = pressure
    return counts


def _add_counts(totals: dict[str, dict[str, int]], slot_id: str, extra: Mapping[str, int]) -> None:
    slot = totals.setdefault(slot_id, _empty_counts())
    for failure_id, count in extra.items():
        if failure_id in slot:
            slot[failure_id] += int(count)


def _known_slot(key: str, known: set[str]) -> str | None:
    if key in known:
        return key
    tail = key.rsplit("|", 1)[-1]
    return tail if tail in known else None


def _slot_from_outcome(key: str, value: Mapping[str, Any], known: set[str]) -> str | None:
    if "[" in key:
        return None
    if slot_id := _known_slot(key, known):
        return slot_id
    raw_id = value.get("model_id")
    return raw_id if isinstance(raw_id, str) and raw_id in known else None


def _slot_upstream(slots_by_id: Mapping[str, Mapping[str, Any]] | None, slot_id: str) -> str | None:
    if not isinstance(slots_by_id, Mapping):
        return None
    entry = slots_by_id.get(slot_id)
    raw = entry.get("upstream_model") if isinstance(entry, Mapping) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _absorb_outcomes(  # noqa: PLR0913
    totals: dict[str, dict[str, int]],
    stale_totals: dict[str, dict[str, int]],
    routing_feedback: Mapping[str, Any],
    known_ids: set[str],
    *,
    slots_by_id: Mapping[str, Mapping[str, Any]] | None,
    now: float,
    window_seconds: float,
    healthy_slots: set[str],
    undated_slots: set[str],
) -> set[str]:
    seen: set[str] = set()
    snap_ts = routing_feedback.get("snapshot_at_utc")
    snap_recent = is_within_recency_window(snap_ts, now=now, window_seconds=window_seconds)
    outcomes = routing_feedback.get("slot_outcomes")
    if not isinstance(outcomes, Mapping):
        return seen
    for raw_key, value in outcomes.items():
        key = str(raw_key)
        if not isinstance(value, Mapping):
            continue
        slot_id = _slot_from_outcome(key, value, known_ids)
        if slot_id is None or is_variant_or_non_chat_row(
            key, value, slot_upstream=_slot_upstream(slots_by_id, slot_id)
        ):
            continue
        eff_ts = row_timestamp(value, snap_ts)
        row_recent = snap_recent and is_within_recency_window(
            eff_ts, now=now, window_seconds=window_seconds
        )
        if snap_recent and has_healthy_pass_in_blob(value, now=now, window_seconds=window_seconds):
            healthy_slots.add(slot_id)
        tally = _tally_blob(value)
        if not row_recent:
            if any(tally.values()):
                _add_counts(stale_totals, slot_id, tally)
            continue
        if parse_timestamp_epoch(eff_ts) is None:
            undated_slots.add(slot_id)
        _add_counts(totals, slot_id, tally)
        seen.add(slot_id)
    return seen


def _absorb_usage_rows(  # noqa: PLR0913
    totals: dict[str, dict[str, int]],
    routing_feedback: Mapping[str, Any],
    known_ids: set[str],
    seen: set[str],
    *,
    slots_by_id: Mapping[str, Mapping[str, Any]] | None,
    now: float,
    window_seconds: float,
    healthy_slots: set[str],
) -> None:
    snap_ts = routing_feedback.get("snapshot_at_utc")
    if not is_within_recency_window(snap_ts, now=now, window_seconds=window_seconds):
        return
    usage = routing_feedback.get("observed_usage")
    rows = usage.get("models") if isinstance(usage, Mapping) else None
    if not isinstance(rows, list):
        return
    for item in rows:
        if not isinstance(item, Mapping):
            continue
        model_id = item.get("model_id")
        if not isinstance(model_id, str) or model_id not in known_ids or model_id in seen:
            continue
        if is_variant_or_non_chat_row(
            model_id, item, slot_upstream=_slot_upstream(slots_by_id, model_id)
        ):
            continue
        if has_healthy_pass_in_blob(item, now=now, window_seconds=window_seconds):
            healthy_slots.add(model_id)
        _add_counts(totals, model_id, _tally_blob(item))


def _absorb_cooldowns(  # noqa: PLR0913
    totals: dict[str, dict[str, int]],
    stale_totals: dict[str, dict[str, int]],
    quota_state: Mapping[str, Any],
    known_ids: set[str],
    *,
    now: float,
    window_seconds: float,
    has_temporal_context: bool,
    undated_feedback_slots: set[str],
) -> None:
    cooldowns = quota_state.get("slot_cooldowns")
    if not isinstance(cooldowns, Mapping):
        return
    for key, value in cooldowns.items():
        if not isinstance(value, Mapping):
            continue
        slot_id = _known_slot(str(key), known_ids)
        if slot_id is None:
            continue
        tally = _cooldown_tally(value)
        if not any(tally.values()):
            continue
        until = parse_timestamp_epoch(value.get("cooldown_until"))
        explicit_ts = parse_timestamp_epoch(row_timestamp(value))
        if until is not None and (now - until) > window_seconds:
            _add_counts(stale_totals, slot_id, tally)
            continue
        if explicit_ts is not None and (now - explicit_ts) > window_seconds:
            _add_counts(stale_totals, slot_id, tally)
            continue
        if (
            until is None
            and explicit_ts is None
            and (has_temporal_context or slot_id not in undated_feedback_slots)
        ):
            _add_counts(stale_totals, slot_id, tally)
            continue
        _add_counts(totals, slot_id, tally)


def evaluate_pause_eligibility(  # noqa: PLR0913
    quota_state: Mapping[str, Any],
    routing_feedback: Mapping[str, Any],
    known_ids: set[str],
    *,
    slots_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    eval_traces_path: Path | None = None,
    now: float | None = None,
    recency_window_seconds: float | None = None,
) -> tuple[dict[str, dict[str, int]], list[dict[str, Any]]]:
    """Return ``(eligible_counts, suppressed_records)`` with recency and healthy-pass checks."""
    moment = time.time() if now is None else float(now)
    window = (
        default_maintain_recency_window_seconds()
        if recency_window_seconds is None
        else max(0.0, float(recency_window_seconds))
    )
    has_temporal_context = (
        now is not None
        or parse_timestamp_epoch(routing_feedback.get("snapshot_at_utc")) is not None
        or (eval_traces_path is not None and eval_traces_path.is_file())
    )
    totals: dict[str, dict[str, int]] = {}
    stale_totals: dict[str, dict[str, int]] = {}
    healthy_slots: set[str] = set()
    undated_feedback_slots: set[str] = set()
    seen = _absorb_outcomes(
        totals,
        stale_totals,
        routing_feedback,
        known_ids,
        slots_by_id=slots_by_id,
        now=moment,
        window_seconds=window,
        healthy_slots=healthy_slots,
        undated_slots=undated_feedback_slots,
    )
    _absorb_usage_rows(
        totals,
        routing_feedback,
        known_ids,
        seen,
        slots_by_id=slots_by_id,
        now=moment,
        window_seconds=window,
        healthy_slots=healthy_slots,
    )
    _absorb_cooldowns(
        totals,
        stale_totals,
        quota_state,
        known_ids,
        now=moment,
        window_seconds=window,
        has_temporal_context=has_temporal_context,
        undated_feedback_slots=undated_feedback_slots,
    )
    for slot_id, is_healthy, row in iter_recent_trace_outcomes(
        eval_traces_path, known_ids, now=moment, window_seconds=window
    ):
        if is_healthy:
            healthy_slots.add(slot_id)
        else:
            _add_counts(totals, slot_id, _tally_blob(row))
    return partition_pause_eligibility(totals, stale_totals, healthy_slots)


def collect_failure_counts(  # noqa: PLR0913
    quota_state: Mapping[str, Any],
    routing_feedback: Mapping[str, Any],
    known_ids: set[str],
    *,
    slots_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    eval_traces_path: Path | None = None,
    now: float | None = None,
    recency_window_seconds: float | None = None,
) -> dict[str, dict[str, int]]:
    """Tally recency-scoped, non-variant chronic failures excluding recently healthy slots."""
    eligible, _suppressed = evaluate_pause_eligibility(
        quota_state,
        routing_feedback,
        known_ids,
        slots_by_id=slots_by_id,
        eval_traces_path=eval_traces_path,
        now=now,
        recency_window_seconds=recency_window_seconds,
    )
    return eligible


__all__ = [
    "CHRONIC_FAILURE_IDS",
    "_read_object",
    "collect_failure_counts",
    "default_maintain_min_recent_failures",
    "default_maintain_recency_window_seconds",
    "evaluate_pause_eligibility",
]
