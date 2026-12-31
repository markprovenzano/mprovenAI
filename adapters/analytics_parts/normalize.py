"""Map redacted eval trajectory records onto star-schema warehouse fields."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.model_check_parts.model_lineage import (
    derive_runtime_host,
    normalize_model_lineage,
)
from mprovenAI.harness.runtime_policy import redact_payload_values, verify_telemetry_redaction

from .trial_class import (
    canary_passed_flag,
    classify_infra_fault,
    load_model_slot_index,
    resolve_canonical_slot,
    timestamp_in_windows,
)

__all__ = [
    "UNSPECIFIED",
    "VALID_SPLITS",
    "canonical_json",
    "load_model_slot_index",
    "normalize_event",
    "redact_event",
    "resolve_split",
    "sha256_text",
]

VALID_SPLITS = frozenset({"dev", "held_out", "canary_poisoned", "canary_clean"})
UNSPECIFIED = "unspecified"


def canonical_json(payload: Mapping[str, Any]) -> str:
    """Serialize a mapping with stable key order for hashing."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_text(text: str) -> str:
    """Return the hex SHA-256 digest of UTF-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def redact_event(record: Mapping[str, Any]) -> dict[str, Any]:
    """Redact secrets and PII, then fail closed when residual sensitive text remains."""
    redacted = dict(redact_payload_values(dict(record), redact_pii=True))
    hits = verify_telemetry_redaction(redacted, check_pii=True)
    if hits:
        raise ValueError(f"unredacted analytics payload detected: {hits}")
    return redacted


def _text(value: Any, default: str = UNSPECIFIED) -> str:
    text = str(value).strip() if value is not None else ""
    return text or default


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def resolve_split(record: Mapping[str, Any]) -> str:
    """Normalize eval split labels, including canary poisoned/clean aliases."""
    provenance = _mapping(record.get("version_provenance"))
    lift = _mapping(record.get("skill_lift_telemetry"))
    raw = _text(provenance.get("split") or record.get("split"), default="dev")
    canary = _text(lift.get("canary_label"), default="")
    if canary == "poisoned":
        return "canary_poisoned"
    if canary == "clean":
        return "canary_clean"
    return raw if raw in VALID_SPLITS else "dev"


def _explicit_bool(mapping: Mapping[str, Any], key: str) -> bool | None:
    val = mapping.get(key)
    return val if isinstance(val, bool) else None


def _has_failure_token(record: Mapping[str, Any], tokens: frozenset[str]) -> bool:
    if _text(record.get("failure_reason"), default="").lower() in tokens:
        return True
    raw_fids = record.get("failure_ids")
    return isinstance(raw_fids, list) and any(
        _text(fid, default="").lower() in tokens for fid in raw_fids
    )


def _has_rubric_failure(record: Mapping[str, Any]) -> bool:
    return _has_failure_token(record, frozenset({"rubric_failed"}))


def _passed_flag(record: Mapping[str, Any]) -> int:
    if (canary_score := canary_passed_flag(record)) is not None:
        return canary_score
    checker = _mapping(record.get("checker_evaluation"))
    bench = _explicit_bool(record, "benchmark_passed")
    screen = _explicit_bool(record, "screen_passed")
    gate = _explicit_bool(record, "gate_passed")
    checker_gate = _explicit_bool(checker, "gate_passed")
    explicit_passed = _explicit_bool(record, "passed")
    status = _text(record.get("status"), default="").lower()
    agreement = _text(checker.get("agreement_status"), default="").lower()
    rejected = (
        False in (bench, screen, gate, checker_gate, explicit_passed)
        or _has_rubric_failure(record)
        or _has_failure_token(record, frozenset({"gate_rejected"}))
        or status in {"blocked", "error", "failed"}
        or agreement in {"blocked", "disagreement_flagged"}
    )
    if rejected:
        return 0
    if bench is True or explicit_passed is True or screen is True:
        return 1
    if "passed" in record and record.get("passed") is None:
        return 0
    return int(status in {"committed", "reviewed", "ok"})


def _verdict_status(record: Mapping[str, Any]) -> str:
    checker = _mapping(record.get("checker_evaluation"))
    return _text(
        record.get("verdict_status") or checker.get("agreement_status") or record.get("status"),
        default="unknown",
    )


def _skill_ids(record: Mapping[str, Any]) -> list[str]:
    raw = record.get("skill_ids")
    return [str(i).strip() for i in raw if str(i).strip()] if isinstance(raw, list) else []


def _tool_calls(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = record.get("tool_calls")
    rows: list[dict[str, Any]] = []
    if isinstance(raw, list) and raw:
        for index, item in enumerate(raw, start=1):
            if isinstance(item, Mapping):
                rows.append(
                    {
                        "tool_id": _text(item.get("tool_id") or item.get("name"), default="tool"),
                        "call_index": _int(item.get("call_index"), default=index) or index,
                        "latency_ms": item.get("latency_ms"),
                    }
                )
            elif str(item).strip():
                rows.append({"tool_id": str(item).strip(), "call_index": index, "latency_ms": None})
    elif isinstance(stages := record.get("stages_executed"), list):
        rows = [
            {"tool_id": str(stage).strip(), "call_index": index, "latency_ms": None}
            for index, stage in enumerate(stages, start=1)
            if str(stage).strip()
        ]
    explicit_tool = _text(record.get("tool_id"), default="")
    if explicit_tool and not any(r["tool_id"] == explicit_tool for r in rows):
        rows.append({"tool_id": explicit_tool, "call_index": len(rows) + 1, "latency_ms": None})
    return rows


def _normalize_case_id(record: Mapping[str, Any], provenance: Mapping[str, Any]) -> str:
    explicit = _text(provenance.get("case_id") or record.get("case_id"), default="")
    if explicit:
        return explicit
    lift = _mapping(record.get("skill_lift_telemetry"))
    base_case = _text(lift.get("base_case_id"), default="")
    mode = _text(lift.get("canary_mode"), default="")
    if base_case and mode in {"baseline", "skill_assisted"}:
        return f"canary:{mode}:{base_case}"
    step = _text(record.get("step_name"), default="")
    for step_prefix, case_prefix in (
        ("eval_canary_skill_assisted_", "canary:skill_assisted:"),
        ("eval_canary_baseline_", "canary:baseline:"),
    ):
        if step.startswith(step_prefix) and len(step) > len(step_prefix):
            return f"{case_prefix}{step[len(step_prefix) :]}"
    return step or UNSPECIFIED


def _resolve_slot_provider_and_upstream(
    slot_id: str,
    *,
    raw_provider: str,
    raw_upstream: str,
    model_slot_index: Mapping[str, Mapping[str, str]] | None,
) -> tuple[str, str]:
    slot_meta = (
        _mapping(model_slot_index.get(slot_id)) if isinstance(model_slot_index, Mapping) else {}
    )
    provider = raw_provider if raw_provider and raw_provider != UNSPECIFIED else ""
    if not provider:
        provider = _text(slot_meta.get("provider"), default="") or UNSPECIFIED
    upstream = raw_upstream if raw_upstream and raw_upstream != UNSPECIFIED else ""
    if not upstream:
        upstream = _text(slot_meta.get("upstream_model"), default="") or slot_id
    return provider, upstream


def _resolve_reviewer_identity(
    checker: Mapping[str, Any],
    model_slot_index: Mapping[str, Mapping[str, str]] | None,
    slot_alias_map: Mapping[str, str] | None = None,
) -> tuple[str, str, str, str]:
    raw_reviewer = _text(checker.get("checker_model_id"), default="")
    if not raw_reviewer:
        return "", "", "", ""
    reviewer_slot = resolve_canonical_slot(
        raw_reviewer, model_slot_index, slot_alias_map, unspecified=UNSPECIFIED
    )
    reviewer_provider, reviewer_upstream = _resolve_slot_provider_and_upstream(
        reviewer_slot,
        raw_provider=_text(
            checker.get("checker_provider") or checker.get("reviewer_provider"), default=""
        ),
        raw_upstream=_text(
            checker.get("checker_upstream_model") or checker.get("reviewer_upstream_model"),
            default="",
        ),
        model_slot_index=model_slot_index,
    )
    return (
        reviewer_slot,
        reviewer_provider,
        reviewer_upstream,
        sha256_text(f"{reviewer_provider}|{reviewer_upstream}|"),
    )


def _local_load_fields(record: Mapping[str, Any]) -> tuple[str | None, int, int | None]:
    raw_state = _text(record.get("local_load_state"), default="")
    if raw_state in {"preloaded_warm", "cold_load"}:
        state: str | None = raw_state
        cold_flag = 1 if raw_state == "cold_load" else 0
    elif isinstance(record.get("local_cold_load"), bool):
        cold_flag = 1 if record["local_cold_load"] else 0
        state = "cold_load" if cold_flag else "preloaded_warm"
    else:
        state, cold_flag = None, 0
    raw_oh = record.get("cold_load_overhead_ms")
    oh = max(0, int(raw_oh)) if isinstance(raw_oh, int) and not isinstance(raw_oh, bool) else None
    return state, cold_flag, oh


def normalize_event(
    record: Mapping[str, Any],
    *,
    model_slot_index: Mapping[str, Mapping[str, str]] | None = None,
    slot_alias_map: Mapping[str, str] | None = None,
    excluded_trace_windows: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project one redacted trajectory mapping onto warehouse dimension and fact fields."""
    redacted = redact_event(record)
    payload_text = canonical_json(redacted)
    event_hash = sha256_text(payload_text)
    provenance = _mapping(redacted.get("version_provenance"))
    checker = _mapping(redacted.get("checker_evaluation"))
    raw_slot_id = _text(redacted.get("selected_model_id") or redacted.get("slot_id"))
    slot_id = resolve_canonical_slot(
        raw_slot_id, model_slot_index, slot_alias_map, unspecified=UNSPECIFIED
    )
    provider, upstream = _resolve_slot_provider_and_upstream(
        slot_id,
        raw_provider=_text(redacted.get("provider") or provenance.get("provider"), default=""),
        raw_upstream=_text(
            provenance.get("upstream_model") or redacted.get("upstream_model"), default=""
        ),
        model_slot_index=model_slot_index,
    )
    reviewer_slot, reviewer_provider, reviewer_upstream, reviewer_listing_hash = (
        _resolve_reviewer_identity(checker, model_slot_index, slot_alias_map)
    )
    listing_src = (
        f"{provider}|{upstream}|{_text(redacted.get('provider_listing_hash'), default='')}"
    )
    input_tokens = max(0, _int(redacted.get("input_tokens")))
    output_tokens = max(0, _int(redacted.get("output_tokens")))
    total_latency = max(0, _int(redacted.get("total_latency_ms") or redacted.get("latency_ms")))
    ttft_ms = min(max(0, _int(redacted.get("ttft_ms"))), total_latency)
    trial_index = max(1, _int(redacted.get("trial_index") or redacted.get("step_index"), default=1))
    timestamp = _text(redacted.get("timestamp_utc"), default="1970-01-01T00:00:00Z")
    verbosity = (output_tokens / input_tokens) if input_tokens else float(output_tokens)
    infra_flag, infra_class = classify_infra_fault(redacted)
    excluded = timestamp_in_windows(timestamp, excluded_trace_windows or ())
    capability = 0 if infra_flag or excluded else 1
    load_state, cold_flag, cold_overhead = _local_load_fields(redacted)
    return {
        "event_hash": event_hash,
        "payload_sha256": event_hash,
        "payload_text": payload_text,
        "timestamp_utc": timestamp,
        "slot_id": slot_id,
        "provider": provider,
        "runtime_host": derive_runtime_host(provider, slot_id=slot_id),
        "upstream_model": upstream,
        "canonical_lineage": normalize_model_lineage(upstream),
        "provider_listing_hash": _text(
            redacted.get("provider_listing_hash"), default=sha256_text(listing_src)
        ),
        "quantization": _text(redacted.get("quantization")),
        "context_window": max(0, _int(redacted.get("context_window"))),
        "case_id": _normalize_case_id(redacted, provenance),
        "suite_id": _text(provenance.get("suite_id") or redacted.get("suite_id"), default="eval"),
        "split": resolve_split(redacted),
        "run_id": _text(redacted.get("episode_id") or redacted.get("run_id") or event_hash[:16]),
        "status": _text(redacted.get("status"), default="unknown"),
        "trial_index": trial_index,
        "ttft_ms": ttft_ms,
        "total_latency_ms": total_latency,
        "output_tokens": output_tokens,
        "cost_usd": max(
            0.0, _float(redacted.get("cost_usd") or redacted.get("estimated_cost_usd"))
        ),
        "verbosity_ratio": verbosity,
        "passed": _passed_flag(redacted),
        "is_infra_fault": infra_flag,
        "infra_fault_class": infra_class,
        "excluded_from_capability": 1 if excluded else 0,
        "is_capability_trial": capability,
        "local_load_state": load_state,
        "local_cold_load": cold_flag,
        "cold_load_overhead_ms": cold_overhead,
        "input_format_id": _text(redacted.get("input_format_id"), default="") or None,
        "output_format_id": _text(redacted.get("output_format_id"), default="") or None,
        "verdict_status": _verdict_status(redacted),
        "skill_ids": _skill_ids(redacted),
        "tool_calls": _tool_calls(redacted),
        "reviewer_slot_id": reviewer_slot,
        "reviewer_provider": reviewer_provider,
        "reviewer_runtime_host": (
            derive_runtime_host(reviewer_provider, slot_id=reviewer_slot) if reviewer_slot else ""
        ),
        "reviewer_upstream_model": reviewer_upstream,
        "reviewer_canonical_lineage": (
            normalize_model_lineage(reviewer_upstream) if reviewer_upstream else ""
        ),
        "reviewer_provider_listing_hash": reviewer_listing_hash,
        "agreement_status": _text(checker.get("agreement_status"), default=""),
        "review_latency_ms": checker.get("checker_latency_ms"),
        "artifact_type": _text(redacted.get("artifact_type"), default="trajectory"),
        "content_sha256": event_hash,
    }
