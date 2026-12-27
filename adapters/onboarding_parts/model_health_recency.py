"""Recency-window parsing, variant/non-chat filtering, and trace ingestion for model health."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.model_check_parts.fault_classification import is_non_chat_endpoint_error
from adapters.quota_parts.admission_policy import load_admission_policy

_EXCLUDED_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "SKIPPED_BY_MODALITY",
        "UPSTREAM_ACCESS_GATE",
        "INTERNAL_PARAM",
        "INTERNAL_ROUTING",
        "INTERNAL_ADAPTER",
        "SKIPPED_POOL_COOLING",
        "SKIPPED_SLOT_TIMEOUT_COOLING",
        "SKIPPED_VARIANT_QUARANTINED",
    }
)
_EXCLUDED_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "skipped_by_modality",
        "access_gated",
        "skipped_pool_cooling",
        "skipped_slot_timeout_cooling",
        "skipped_variant_quarantined",
        "internal_param_error",
        "internal_routing_error",
        "internal_adapter_error",
    }
)
_CLIENT_ERROR_CODES: frozenset[int] = frozenset({400, 404, 422})


def default_maintain_recency_window_seconds() -> float:
    """Load catalog-declared ``maintain_recency_window_seconds`` from ``resilience.json``."""
    return float(load_admission_policy().maintain_recency_window_seconds)


def default_maintain_min_recent_failures() -> int:
    """Load catalog-declared ``maintain_min_recent_failures`` from ``resilience.json``."""
    return max(1, int(load_admission_policy().maintain_min_recent_failures))


def is_timeout_only_counts(counts: Mapping[str, int]) -> bool:
    """Return True when chronic tallies contain solely transient ``provider_timeout`` counts."""
    return (
        int(counts.get("provider_timeout", 0)) > 0
        and int(counts.get("billing_required", 0)) == 0
        and int(counts.get("model_unavailable", 0)) == 0
    )


def nonneg_int(value: Any) -> int:
    """Return a non-negative integer, or zero when ``value`` is not a count."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def read_json_object(path: Path) -> dict[str, Any]:
    """Load a JSON object, returning an empty object when the file is absent."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(payload) if isinstance(payload, Mapping) else {}


def parse_timestamp_epoch(raw: Any) -> float | None:
    """Parse an ISO-8601 UTC string or positive epoch number into seconds since epoch."""
    if isinstance(raw, int | float) and not isinstance(raw, bool) and float(raw) > 0:
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).timestamp()


def is_within_recency_window(raw_ts: Any, *, now: float, window_seconds: float) -> bool:
    """Return True when ``raw_ts`` is absent (legacy undated) or inside ``window_seconds``."""
    ts = parse_timestamp_epoch(raw_ts)
    if ts is None:
        return True
    return (now - ts) <= max(0.0, float(window_seconds))


def row_timestamp(blob: Mapping[str, Any], fallback_ts: Any = None) -> Any:
    """Extract the most relevant recency timestamp field from one outcome or trace blob."""
    for key in (
        "last_failure_at_utc",
        "last_evaluated_at",
        "timestamp_utc",
        "recorded_at_utc",
        "updated_at",
        "last_failure_at",
    ):
        if blob.get(key) is not None:
            return blob.get(key)
    return fallback_ts


def is_variant_or_non_chat_row(
    key: str,
    blob: Mapping[str, Any],
    *,
    slot_upstream: str | None = None,
) -> bool:
    """Return True for variant overrides, 400/404 variant faults, or non-chat exclusions."""
    row_up = str(blob.get("upstream_model") or "").strip().lower()
    base_up = str(slot_upstream or "").strip().lower()
    is_variant = (
        "[" in key
        or bool(blob.get("is_exploration_variant"))
        or bool(str(blob.get("upstream_model_override") or "").strip())
        or str(blob.get("fault_scope") or "").strip().lower() == "variant"
        or (bool(row_up) and bool(base_up) and row_up != base_up)
    )
    if is_variant:
        return True
    fc = str(blob.get("fault_class") or "").strip().upper()
    reason = str(blob.get("failure_reason") or blob.get("failure_id") or "").strip().lower()
    err_detail = str(blob.get("last_error_reason") or "").strip()
    code = blob.get("last_http_status")
    return (
        fc in _EXCLUDED_FAULT_CLASSES
        or reason in _EXCLUDED_FAILURE_REASONS
        or (bool(err_detail) and is_non_chat_endpoint_error(err_detail))
        or (isinstance(code, int) and not isinstance(code, bool) and code in _CLIENT_ERROR_CODES)
    )


def has_healthy_pass_in_blob(
    blob: Mapping[str, Any],
    *,
    now: float | None = None,
    window_seconds: float | None = None,
) -> bool:
    """Return True when an outcome blob records at least one recent healthy passing run."""
    raw_ok_ts = blob.get("last_success_at_utc")
    if raw_ok_ts is not None and now is not None and window_seconds is not None:
        ok_epoch = parse_timestamp_epoch(raw_ok_ts)
        if ok_epoch is not None:
            return (now - ok_epoch) <= max(0.0, float(window_seconds))
    if nonneg_int(blob.get("passed_runs")) > 0:
        return True
    samples = max(
        nonneg_int(blob.get("capability_runs")),
        nonneg_int(blob.get("sample_count")),
        nonneg_int(blob.get("requests")),
    )
    if samples <= 0:
        return False
    raw_rate = blob.get("pass_rate")
    if isinstance(raw_rate, int | float) and not isinstance(raw_rate, bool) and float(raw_rate) > 0:
        return True
    return str(blob.get("health_status") or "").strip().lower() == "healthy"


def _parse_trace_row(raw_line: str) -> Mapping[str, Any] | None:
    text = raw_line.strip()
    if not text:
        return None
    try:
        row = json.loads(text)
    except json.JSONDecodeError:
        return None
    return row if isinstance(row, Mapping) else None


def _trace_is_healthy_pass(row: Mapping[str, Any]) -> bool:
    ce = row.get("checker_evaluation")
    agreed = isinstance(ce, Mapping) and str(ce.get("agreement_status") or "") == "agreed"
    return str(row.get("status") or "") in {"reviewed", "committed", "ok"} and (
        agreed or not row.get("failure_ids")
    )


def iter_recent_trace_outcomes(
    traces_path: Path | None,
    known_ids: set[str],
    *,
    now: float,
    window_seconds: float,
) -> list[tuple[str, bool, Mapping[str, Any]]]:
    """Return ``(slot_id, is_healthy_pass, row)`` tuples for recent non-variant trace rows."""
    if traces_path is None or not traces_path.is_file():
        return []
    try:
        lines = traces_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[tuple[str, bool, Mapping[str, Any]]] = []
    for raw_line in lines:
        row = _parse_trace_row(raw_line)
        if row is None or str(row.get("step_name") or "").startswith("eval_variant_"):
            continue
        slot_id = str(row.get("selected_model_id") or "").strip()
        if slot_id not in known_ids:
            continue
        if not is_within_recency_window(row_timestamp(row), now=now, window_seconds=window_seconds):
            continue
        if is_variant_or_non_chat_row(slot_id, row):
            continue
        rows.append((slot_id, _trace_is_healthy_pass(row), row))
    return rows


def retired_upstreams_for_provider(workspace: Path, provider: str) -> set[str]:
    """Return retired upstream model IDs for ``provider`` from ``catalogs/models_retired.json``."""
    data = read_json_object(workspace / "catalogs" / "models_retired.json")
    rows = data.get("retired_models")
    if not isinstance(rows, list):
        return set()
    clean_provider = provider.strip()
    return {
        str(row.get("upstream_model") or "").strip()
        for row in rows
        if isinstance(row, Mapping)
        and str(row.get("provider") or "").strip() == clean_provider
        and str(row.get("upstream_model") or "").strip()
    }


def replacement_model_ids(
    slot: Mapping[str, Any], discovered: Sequence[str], retired_upstreams: set[str] | None = None
) -> list[str]:
    """Return discovered upstream ids excluding the current and retired upstream models."""
    current = str(slot.get("upstream_model") or "").strip()
    blocked = retired_upstreams or set()
    return [item for item in discovered if item != current and item not in blocked]


def partition_pause_eligibility(
    totals: Mapping[str, dict[str, int]],
    stale_totals: Mapping[str, dict[str, int]],
    healthy_slots: set[str],
) -> tuple[dict[str, dict[str, int]], list[dict[str, Any]]]:
    """Partition tallied slot failures into eligible pause counts and suppressed records."""
    eligible: dict[str, dict[str, int]] = {}
    suppressed: list[dict[str, Any]] = []
    for slot_id, counts in sorted(totals.items()):
        if not any(counts.values()):
            continue
        if slot_id in healthy_slots:
            suppressed.append(
                {
                    "model_id": slot_id,
                    "reason": "recent_healthy_passes",
                    "failure_counts": dict(counts),
                }
            )
            continue
        if is_timeout_only_counts(counts):
            suppressed.append(
                {
                    "model_id": slot_id,
                    "reason": "intermittent_timeout_isolated",
                    "failure_counts": dict(counts),
                }
            )
            continue
        eligible[slot_id] = counts
    for slot_id, scounts in sorted(stale_totals.items()):
        if slot_id in totals or not any(scounts.values()):
            continue
        reason = (
            "recent_healthy_passes" if slot_id in healthy_slots else "stale_evidence_outside_window"
        )
        suppressed.append({"model_id": slot_id, "reason": reason, "failure_counts": dict(scounts)})
    return eligible, suppressed


def probe_slot_models(
    slot: Mapping[str, Any],
    *,
    preferred_secret_backend: str | None = None,
    timeout_seconds: int = 5,
) -> list[str]:
    """Probe one slot ``/models`` list with optional preferred secret backend."""
    from adapters.onboarding_parts.provider_probe_helpers import (  # noqa: PLC0415
        rewrite_secret_backend,
    )
    from adapters.secrets import build_default_secret_resolver_registry  # noqa: PLC0415
    from adapters.transport import GenericCatalogModelAdapter  # noqa: PLC0415

    raw_ref = str(slot.get("secret_ref") or "").strip() or None
    sec_ovr = (
        rewrite_secret_backend(raw_ref, preferred_secret_backend)
        if raw_ref and preferred_secret_backend
        else None
    )
    resolver = build_default_secret_resolver_registry() if (raw_ref or sec_ovr) else None
    adapter = GenericCatalogModelAdapter.for_catalog_models({"models": [slot]})
    result = adapter.probe_endpoint_reachability(
        slot,
        secret_resolver=resolver,
        secret_ref_override=sec_ovr,
        health_paths=("/models",),
        timeout_seconds=timeout_seconds,
    )
    raw = result.get("discovered_models") if isinstance(result, Mapping) else None
    return [str(item).strip() for item in raw if str(item).strip()] if isinstance(raw, list) else []


__all__ = [
    "default_maintain_min_recent_failures",
    "default_maintain_recency_window_seconds",
    "has_healthy_pass_in_blob",
    "is_timeout_only_counts",
    "is_variant_or_non_chat_row",
    "is_within_recency_window",
    "iter_recent_trace_outcomes",
    "nonneg_int",
    "parse_timestamp_epoch",
    "partition_pause_eligibility",
    "probe_slot_models",
    "read_json_object",
    "replacement_model_ids",
    "retired_upstreams_for_provider",
    "row_timestamp",
]
