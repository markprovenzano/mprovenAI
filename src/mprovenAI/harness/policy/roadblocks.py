"""Roadblock record construction, ledger summaries, and persistence policy application."""

import json
from collections.abc import Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from typing import Any

from mprovenAI.harness.policy.constants import (
    MAX_LEDGER_ROADBLOCKS,
    MAX_ROADBLOCK_SUMMARY_CHARS,
    VALID_PACING_MODES,
    VALID_ROADBLOCK_PERSISTENCE_MODES,
    VALID_ROADBLOCK_SOURCES,
    VALID_USAGE_UPDATE_MODES,
)
from mprovenAI.harness.policy.redaction import redact_sensitive_text
from mprovenAI.harness.policy.support import _clean_string_list, _non_blank_str, _utc_now_iso


def _redact_summary(summary: str) -> str:
    """Redact any secret or PII patterns and bound summary length cleanly."""
    cleaned = redact_sensitive_text(" ".join(summary.split()).strip(), redact_pii=True)
    if not cleaned:
        return "Blocked microstep surfaced for deterministic review."
    if len(cleaned) <= MAX_ROADBLOCK_SUMMARY_CHARS:
        return cleaned
    return f"{cleaned[: MAX_ROADBLOCK_SUMMARY_CHARS - 3]}..."


def resolve_roadblock_persistence_policy(
    profile: Mapping[str, Any],
    *,
    goal: Mapping[str, Any] | None = None,
    explicit_mode: str | None = None,
    explicit_log_path: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve selectable roadblock persistence mode and bounds from catalog policy."""
    raw_policy = profile.get("roadblock_persistence_policy")
    policy_map: Mapping[str, Any] = raw_policy if isinstance(raw_policy, Mapping) else {}
    raw_available = policy_map.get("available_modes")
    available = (
        [
            str(item).strip()
            for item in raw_available
            if isinstance(item, str) and item.strip() in VALID_ROADBLOCK_PERSISTENCE_MODES
        ]
        if isinstance(raw_available, list) and raw_available
        else sorted(VALID_ROADBLOCK_PERSISTENCE_MODES)
    )
    default_mode = _non_blank_str(policy_map.get("mode")) or "ledger_embedded"
    requested = _non_blank_str(explicit_mode)
    if requested is None and isinstance(goal, Mapping):
        requested = _non_blank_str(goal.get("roadblock_persistence_mode"))
    active_mode = requested or default_mode
    if active_mode not in VALID_ROADBLOCK_PERSISTENCE_MODES or active_mode not in available:
        return (
            None,
            f"roadblock_persistence_mode {active_mode!r} outside allowed modes {available}",
        )

    raw_max = policy_map.get("max_ledger_entries", MAX_LEDGER_ROADBLOCKS)
    max_entries = (
        int(raw_max)
        if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max >= 1
        else MAX_LEDGER_ROADBLOCKS
    )
    companion_ref = (
        str(explicit_log_path)
        if explicit_log_path is not None
        else (_non_blank_str(policy_map.get("companion_log_path")) or "roadblocks.jsonl")
    )
    return (
        {
            "mode": active_mode,
            "available_modes": available,
            "max_ledger_entries": max_entries,
            "companion_log_path": companion_ref,
            "redact_secrets": bool(policy_map.get("redact_secrets", True)),
        },
        None,
    )


def append_roadblock_to_jsonl(log_path: Path, record: Mapping[str, Any]) -> None:
    """Append one redacted schema-valid ``roadblock_record`` JSON line to disk."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), sort_keys=True) + "\n"
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def apply_roadblock_persistence_to_ledger(
    state: Mapping[str, Any],
    roadblocks: Sequence[Mapping[str, Any]],
    *,
    policy: Mapping[str, Any],
    log_ref: str | None = None,
) -> dict[str, Any]:
    """Apply catalog-selected roadblock persistence mode to a candidate Ledger copy."""
    if not roadblocks:
        return dict(state)
    mode = str(policy.get("mode", "ledger_embedded"))
    max_entries = int(policy.get("max_ledger_entries", MAX_LEDGER_ROADBLOCKS))
    updated = dict(state)
    if mode in {"ledger_embedded", "dual_ledger_and_jsonl"}:
        for record in roadblocks:
            updated = record_roadblock_in_ledger(updated, record, max_entries=max_entries)
    if mode in {"companion_jsonl", "dual_ledger_and_jsonl"} and log_ref:
        updated["roadblocks_log_ref"] = log_ref
    return updated


def build_roadblock_record(  # noqa: PLR0913
    *,
    source: str,
    harness_id: str,
    step_name: str,
    stage: str,
    summary: str,
    gate_id: str | None = None,
    failure_id: str | None = None,
    occurrence_count: int = 1,
    ratchet_status: str = "captured",
    attempt_count: int | None = None,
    attempted_models: Sequence[str] = (),
    pacing_mode: str | None = None,
    usage_update_mode: str | None = None,
    total_tokens: int | None = None,
) -> dict[str, Any]:
    """Construct a schema-valid, redacted ``roadblock_record`` payload."""
    normalized_source = source if source in VALID_ROADBLOCK_SOURCES else "post_call_gate"
    redacted_step = redact_sensitive_text(step_name.strip(), redact_pii=True) or "unknown"
    redacted_summary = _redact_summary(summary)
    fingerprint_basis = "|".join(
        [
            normalized_source,
            harness_id.strip(),
            redacted_step,
            stage.strip(),
            gate_id or "",
            failure_id or "",
            redacted_summary.lower(),
        ]
    )
    digest = sha256(fingerprint_basis.encode("utf-8")).hexdigest()
    record: dict[str, Any] = {
        "roadblock_id": f"rb-{digest[:12]}",
        "captured_at_utc": _utc_now_iso(),
        "source": normalized_source,
        "harness_id": harness_id.strip() or "unknown",
        "step_name": redacted_step,
        "stage": stage.strip() or "unknown",
        "gate_id": gate_id.strip() if isinstance(gate_id, str) and gate_id.strip() else None,
        "failure_id": (
            failure_id.strip() if isinstance(failure_id, str) and failure_id.strip() else None
        ),
        "disagreement_summary": redacted_summary,
        "payload_fingerprint": f"sha256:{digest[:16]}",
        "occurrence_count": max(1, int(occurrence_count)),
        "ratchet_status": ratchet_status,
        "schema_maturity": "provisional",
    }
    _attach_optional_roadblock_metrics(
        record,
        attempt_count=attempt_count,
        attempted_models=attempted_models,
        pacing_mode=pacing_mode,
        usage_update_mode=usage_update_mode,
        total_tokens=total_tokens,
    )
    return record


def _attach_optional_roadblock_metrics(  # noqa: PLR0913
    record: dict[str, Any],
    *,
    attempt_count: int | None,
    attempted_models: Sequence[str],
    pacing_mode: str | None,
    usage_update_mode: str | None,
    total_tokens: int | None,
) -> None:
    """Attach optional provisional retry, routing, and token fields onto a roadblock record."""
    if (
        isinstance(attempt_count, int)
        and not isinstance(attempt_count, bool)
        and attempt_count >= 1
    ):
        record["attempt_count"] = attempt_count
    cleaned_models = _clean_string_list(attempted_models, deduplicate=True)
    if cleaned_models:
        record["attempted_models"] = cleaned_models
    if _non_blank_str(pacing_mode) in VALID_PACING_MODES:
        record["pacing_mode"] = _non_blank_str(pacing_mode)
    if _non_blank_str(usage_update_mode) in VALID_USAGE_UPDATE_MODES:
        record["usage_update_mode"] = _non_blank_str(usage_update_mode)
    if isinstance(total_tokens, int) and not isinstance(total_tokens, bool) and total_tokens >= 0:
        record["total_tokens"] = total_tokens


def to_ledger_roadblock_summary(record: Mapping[str, Any]) -> dict[str, Any]:
    """Project a full ``roadblock_record`` into a compact ``ledger['roadblocks']`` summary."""
    return {
        "roadblock_id": str(record["roadblock_id"]),
        "stage": str(record["stage"]),
        "gate_id": record.get("gate_id"),
        "failure_id": record.get("failure_id"),
        "summary": str(record["disagreement_summary"]),
        "ratchet_status": str(record.get("ratchet_status", "captured")),
    }


def record_roadblock_in_ledger(
    state: Mapping[str, Any],
    record: Mapping[str, Any],
    *,
    max_entries: int = MAX_LEDGER_ROADBLOCKS,
) -> dict[str, Any]:
    """Return an updated Ledger copy with deduplicated, bounded ``roadblocks`` summaries."""
    limit = max(1, int(max_entries))
    existing = state.get("roadblocks")
    entries: list[dict[str, Any]] = (
        [dict(item) for item in existing if isinstance(item, Mapping)]
        if isinstance(existing, list)
        else []
    )
    compact = to_ledger_roadblock_summary(record)
    target_id = compact["roadblock_id"]
    deduped = [item for item in entries if item.get("roadblock_id") != target_id]
    deduped.append(compact)
    return {
        **state,
        "roadblocks": deduped[-limit:],
    }
