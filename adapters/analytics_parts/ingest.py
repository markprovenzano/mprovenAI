"""Idempotent event-hash ingestion and SCD Type 2 dimension maintenance."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.model_check_parts.model_lineage import (
    derive_runtime_host,
    normalize_model_lineage,
)

from .backend import WarehouseConnection
from .normalize import UNSPECIFIED, sha256_text

MODEL_ATTRS = (
    "provider",
    "upstream_model",
    "provider_listing_hash",
    "quantization",
    "context_window",
)


def next_sk(conn: WarehouseConnection, counter_name: str) -> int:
    """Allocate the next surrogate key from ``sk_counters``."""
    row = conn.fetchone(
        "SELECT next_value FROM sk_counters WHERE counter_name = ?", (counter_name,)
    )
    if row is None:
        conn.execute(
            "INSERT INTO sk_counters (counter_name, next_value) VALUES (?, ?)",
            (counter_name, 2),
        )
        return 1
    current = int(row[0])
    conn.execute(
        "UPDATE sk_counters SET next_value = ? WHERE counter_name = ?",
        (current + 1, counter_name),
    )
    return current


def event_already_ingested(conn: WarehouseConnection, event_hash: str) -> bool:
    """Return True when ``event_hash`` is already recorded."""
    row = conn.fetchone("SELECT event_hash FROM ingest_events WHERE event_hash = ?", (event_hash,))
    return row is not None


def _current_model_row(conn: WarehouseConnection, slot_id: str, upstream_model: str) -> Any:
    return conn.fetchone(
        """
        SELECT model_sk, provider, upstream_model, provider_listing_hash,
               quantization, context_window
        FROM dim_models WHERE slot_id = ? AND upstream_model = ? AND is_current = 1
        """,
        (slot_id, upstream_model),
    )


def upsert_model_scd2(conn: WarehouseConnection, event: Mapping[str, Any]) -> int:
    """Insert or version a ``dim_models`` row keyed on ``(slot_id, upstream_model)``."""
    current = _current_model_row(conn, str(event["slot_id"]), str(event["upstream_model"]))
    incoming = tuple(event[name] for name in MODEL_ATTRS)
    if current is not None:
        existing = tuple(current[1:])
        if existing == incoming:
            return int(current[0])
        conn.execute(
            """
            UPDATE dim_models
            SET is_current = 0, effective_to_utc = ?
            WHERE model_sk = ?
            """,
            (event["timestamp_utc"], int(current[0])),
        )
    model_sk = next_sk(conn, "dim_models")
    canonical_lineage = str(
        event.get("canonical_lineage") or normalize_model_lineage(str(event["upstream_model"]))
    )
    runtime_host = str(
        event.get("runtime_host")
        or derive_runtime_host(str(event["provider"]), slot_id=str(event["slot_id"]))
    )
    conn.execute(
        """
        INSERT INTO dim_models (
          model_sk, slot_id, provider, upstream_model, canonical_lineage, runtime_host,
          provider_listing_hash, quantization, context_window,
          effective_from_utc, effective_to_utc, is_current
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 1)
        """,
        (
            model_sk,
            event["slot_id"],
            event["provider"],
            event["upstream_model"],
            canonical_lineage,
            runtime_host,
            event["provider_listing_hash"],
            event["quantization"],
            event["context_window"],
            event["timestamp_utc"],
        ),
    )
    return model_sk


def upsert_case(conn: WarehouseConnection, event: Mapping[str, Any]) -> int:
    """Return the ``dim_cases`` surrogate key for this event."""
    row = conn.fetchone(
        "SELECT case_sk FROM dim_cases WHERE case_id = ? AND suite_id = ? AND split = ?",
        (event["case_id"], event["suite_id"], event["split"]),
    )
    if row is not None:
        return int(row[0])
    case_sk = next_sk(conn, "dim_cases")
    conn.execute(
        "INSERT INTO dim_cases (case_sk, case_id, suite_id, split) VALUES (?, ?, ?, ?)",
        (case_sk, event["case_id"], event["suite_id"], event["split"]),
    )
    return case_sk


def upsert_artifact(conn: WarehouseConnection, event: Mapping[str, Any]) -> int:
    """Return the ``dim_artifacts`` surrogate key for this content hash."""
    row = conn.fetchone(
        "SELECT artifact_sk FROM dim_artifacts WHERE content_sha256 = ?",
        (event["content_sha256"],),
    )
    if row is not None:
        return int(row[0])
    artifact_sk = next_sk(conn, "dim_artifacts")
    conn.execute(
        "INSERT INTO dim_artifacts (artifact_sk, content_sha256, artifact_type) VALUES (?, ?, ?)",
        (artifact_sk, event["content_sha256"], event["artifact_type"]),
    )
    return artifact_sk


def upsert_payload(conn: WarehouseConnection, event: Mapping[str, Any]) -> None:
    """Store the redacted payload in the cold ``dim_payloads`` dimension."""
    row = conn.fetchone(
        "SELECT payload_sha256 FROM dim_payloads WHERE payload_sha256 = ?",
        (event["payload_sha256"],),
    )
    if row is None:
        conn.execute(
            """
            INSERT INTO dim_payloads (payload_sha256, payload_text, ingested_at_utc)
            VALUES (?, ?, ?)
            """,
            (event["payload_sha256"], event["payload_text"], event["timestamp_utc"]),
        )


def _insert_skills(conn: WarehouseConnection, trial_sk: int, skill_ids: list[str]) -> None:
    for skill_id in skill_ids:
        conn.execute(
            "INSERT INTO bridge_trial_skills (trial_sk, skill_id) VALUES (?, ?)",
            (trial_sk, skill_id),
        )


def _insert_tool_calls(
    conn: WarehouseConnection, trial_sk: int, tool_calls: list[Mapping[str, Any]], payload_sha: str
) -> None:
    for item in tool_calls:
        latency = item.get("latency_ms")
        conn.execute(
            """
            INSERT INTO fact_tool_calls (
              tool_call_sk, trial_sk, tool_id, call_index, latency_ms, payload_sha256
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                next_sk(conn, "fact_tool_calls"),
                trial_sk,
                item["tool_id"],
                int(item["call_index"]),
                None if latency is None else int(latency),
                payload_sha,
            ),
        )


def _insert_review(conn: WarehouseConnection, trial_sk: int, event: Mapping[str, Any]) -> None:
    if not event.get("agreement_status"):
        return
    reviewer_sk = None
    reviewer_slot = str(event.get("reviewer_slot_id") or "").strip()
    if reviewer_slot:
        reviewer_provider = str(event.get("reviewer_provider") or "").strip() or UNSPECIFIED
        reviewer_upstream = str(event.get("reviewer_upstream_model") or "").strip() or reviewer_slot
        reviewer_listing_hash = str(
            event.get("reviewer_provider_listing_hash") or ""
        ).strip() or sha256_text(f"{reviewer_provider}|{reviewer_upstream}|")
        reviewer_event = {
            "slot_id": reviewer_slot,
            "provider": reviewer_provider,
            "runtime_host": str(
                event.get("reviewer_runtime_host")
                or derive_runtime_host(reviewer_provider, slot_id=reviewer_slot)
            ),
            "upstream_model": reviewer_upstream,
            "canonical_lineage": str(
                event.get("reviewer_canonical_lineage")
                or normalize_model_lineage(reviewer_upstream)
            ),
            "provider_listing_hash": reviewer_listing_hash,
            "quantization": UNSPECIFIED,
            "context_window": 0,
            "timestamp_utc": event["timestamp_utc"],
        }
        reviewer_sk = upsert_model_scd2(conn, reviewer_event)
    latency = event.get("review_latency_ms")
    conn.execute(
        """
        INSERT INTO fact_reviews (
          review_sk, trial_sk, reviewer_model_sk, agreement_status, verdict_status, latency_ms
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            next_sk(conn, "fact_reviews"),
            trial_sk,
            reviewer_sk,
            event["agreement_status"],
            event["verdict_status"],
            None if latency is None else int(latency),
        ),
    )


def ingest_normalized_event(conn: WarehouseConnection, event: Mapping[str, Any]) -> str:
    """Insert one normalized event or report a duplicate ``event_hash``."""
    event_hash = str(event["event_hash"])
    if event_already_ingested(conn, event_hash):
        conn.execute(
            "UPDATE fact_trials SET passed = ? WHERE event_hash = ? AND passed != ?",
            (int(event["passed"]), event_hash, int(event["passed"])),
        )
        return "deduplicated"
    model_sk = upsert_model_scd2(conn, event)
    case_sk = upsert_case(conn, event)
    upsert_artifact(conn, event)
    upsert_payload(conn, event)
    run_sk = next_sk(conn, "fact_runs")
    trial_sk = next_sk(conn, "fact_trials")
    conn.execute(
        """
        INSERT INTO fact_runs (
          run_sk, event_hash, run_id, started_at_utc, model_sk, case_sk, status
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_sk,
            event_hash,
            event["run_id"],
            event["timestamp_utc"],
            model_sk,
            case_sk,
            event["status"],
        ),
    )
    conn.execute(
        """
        INSERT INTO fact_trials (
          trial_sk, event_hash, run_sk, model_sk, case_sk, trial_index, ttft_ms,
          total_latency_ms, output_tokens, cost_usd, verbosity_ratio, passed,
          verdict_status, observed_at_utc, payload_sha256, is_capability_trial,
          is_infra_fault, infra_fault_class, excluded_from_capability,
          local_load_state, local_cold_load, cold_load_overhead_ms,
          input_format_id, output_format_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            trial_sk,
            event_hash,
            run_sk,
            model_sk,
            case_sk,
            event["trial_index"],
            event["ttft_ms"],
            event["total_latency_ms"],
            event["output_tokens"],
            event["cost_usd"],
            event["verbosity_ratio"],
            event["passed"],
            event["verdict_status"],
            event["timestamp_utc"],
            event["payload_sha256"],
            int(event.get("is_capability_trial", 1)),
            int(event.get("is_infra_fault", 0)),
            str(event.get("infra_fault_class") or ""),
            int(event.get("excluded_from_capability", 0)),
            event.get("local_load_state"),
            int(event.get("local_cold_load", 0)),
            event.get("cold_load_overhead_ms"),
            event.get("input_format_id"),
            event.get("output_format_id"),
        ),
    )
    _insert_skills(conn, trial_sk, list(event.get("skill_ids") or []))
    _insert_tool_calls(conn, trial_sk, list(event.get("tool_calls") or []), event["payload_sha256"])
    _insert_review(conn, trial_sk, event)
    conn.execute(
        "INSERT INTO ingest_events (event_hash, ingested_at_utc) VALUES (?, ?)",
        (event_hash, event["timestamp_utc"]),
    )
    return "ingested"
