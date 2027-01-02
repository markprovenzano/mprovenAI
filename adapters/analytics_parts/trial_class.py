"""Canary ground-truth pass scoring, infra-fault classification, and trace-window filters."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.fault_classification import is_non_chat_endpoint_error
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import build_legacy_slot_alias_map

INFRA_FAILURE_IDS: frozenset[str] = frozenset(
    {
        "rate_limit_exceeded",
        "skipped_pool_cooling",
        "skipped_slot_timeout_cooling",
        "skipped_by_modality",
        "access_gated",
        "provider_timeout",
        "request_timeout",
        "endpoint_unreachable",
        "connection_refused",
        "upstream_503_overloaded",
        "http_404_not_found",
        "http_400_bad_request",
        "billing_tier_unavailable",
        "auth_error",
        "secret_unavailable",
        "checker_unavailable",
    }
)
INFRA_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "UPSTREAM_PROVIDER_FAULT",
        "UPSTREAM_ACCESS_GATE",
        "SKIPPED_BY_MODALITY",
        "SKIPPED_POOL_COOLING",
        "SKIPPED_SLOT_TIMEOUT_COOLING",
        "upstream_provider_fault",
        "upstream_access_gate",
        "skipped_by_modality",
        "skipped_pool_cooling",
        "skipped_slot_timeout_cooling",
    }
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _token_set(record: Mapping[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for key in ("failure_id", "fault_class", "failure_reason", "status", "error_class"):
        token = _text(record.get(key))
        if token:
            tokens.add(token)
            tokens.add(token.lower())
    raw_ids = record.get("failure_ids")
    if isinstance(raw_ids, list):
        for item in raw_ids:
            token = _text(item)
            if token:
                tokens.add(token)
                tokens.add(token.lower())
    err = _mapping(record.get("error"))
    for key in ("failure_id", "fault_class", "failure_reason"):
        token = _text(err.get(key))
        if token:
            tokens.add(token)
            tokens.add(token.lower())
    return tokens


def classify_infra_fault(record: Mapping[str, Any]) -> tuple[int, str]:
    """Return ``(is_infra_fault, infra_fault_class)`` for one trajectory mapping."""
    owner = _text(record.get("fault_owner") or record.get("fault_role")).lower()
    if owner in {"harness", "checker"}:
        return 1, "checker_unavailable" if owner == "checker" else "harness"
    tokens = _token_set(record)
    if any(t.startswith("checker:") for t in tokens):
        return 1, "checker_unavailable"
    for fault_id in sorted(INFRA_FAILURE_IDS):
        if fault_id in tokens:
            return 1, fault_id
    for fault_class in (
        "UPSTREAM_PROVIDER_FAULT",
        "UPSTREAM_ACCESS_GATE",
        "SKIPPED_BY_MODALITY",
        "SKIPPED_POOL_COOLING",
        "SKIPPED_SLOT_TIMEOUT_COOLING",
    ):
        if fault_class in tokens or fault_class.lower() in tokens:
            return 1, fault_class
    err_msg = _text(record.get("last_error_reason") or _mapping(record.get("error")).get("detail"))
    if err_msg and is_non_chat_endpoint_error(err_msg):
        return 1, "SKIPPED_BY_MODALITY"
    return 0, ""


def canary_passed_flag(record: Mapping[str, Any]) -> int | None:
    """Score canary ground truth when ``skill_lift_telemetry`` is present."""
    lift = _mapping(record.get("skill_lift_telemetry"))
    if not lift:
        return None
    label = _text(lift.get("canary_label")).lower()
    if label == "poisoned":
        return 1 if bool(lift.get("defect_caught")) else 0
    if label == "clean":
        observed = _text(lift.get("observed_verdict")).lower()
        clean_ok = (not bool(lift.get("false_positive"))) and observed == "approved"
        return 1 if clean_ok else 0
    return None


def timestamp_in_windows(timestamp_utc: str, windows: Sequence[Mapping[str, Any]]) -> bool:
    """Return True when ``timestamp_utc`` falls inside any inclusive declared window."""
    stamp = timestamp_utc.strip()
    if not stamp:
        return False
    for window in windows:
        start = _text(window.get("start_utc"))
        end = _text(window.get("end_utc"))
        if start and end and start <= stamp <= end:
            return True
    return False


def _active_telemetry_entry(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    entries = payload.get("telemetry")
    if not isinstance(entries, list):
        return None
    chosen: Mapping[str, Any] | None = None
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if chosen is None:
            chosen = entry
        if _text(entry.get("status")).lower() == "active":
            return entry
    return chosen


def _windows_from_entry(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = entry.get("excluded_trace_windows")
    if not isinstance(raw, list):
        raw = _mapping(entry.get("income_reach_reward_policy")).get("excluded_trace_windows")
    if not isinstance(raw, list):
        return []
    windows: list[dict[str, Any]] = []
    for item in raw:
        if (
            isinstance(item, Mapping)
            and _text(item.get("start_utc"))
            and _text(item.get("end_utc"))
        ):
            windows.append(dict(item))
    return windows


def load_excluded_trace_windows(catalogs_dir: Path | None = None) -> list[dict[str, Any]]:
    """Load optional read-only ``excluded_trace_windows`` from the active telemetry entry."""
    root = catalogs_dir or Path("catalogs")
    payload, err = load_catalog_payload(root / "telemetry.json")
    if err is not None or not isinstance(payload, Mapping):
        return []
    chosen = _active_telemetry_entry(payload)
    if chosen is None:
        return []
    return _windows_from_entry(chosen)


def _add_slot_meta(  # noqa: PLR0913
    index: dict[str, dict[str, str]],
    slot_id: str,
    provider: str,
    upstream: str,
    *,
    canonical_slot_id: str = "",
    only_missing: bool = False,
) -> None:
    if not slot_id:
        return
    meta = index.setdefault(slot_id, {})
    if provider and (not only_missing or "provider" not in meta):
        meta["provider"] = provider
    if upstream and (not only_missing or "upstream_model" not in meta):
        meta["upstream_model"] = upstream
    if canonical_slot_id and (not only_missing or "canonical_slot_id" not in meta):
        meta["canonical_slot_id"] = canonical_slot_id


def load_model_slot_index(catalogs_dir: Path | None = None) -> dict[str, dict[str, str]]:
    """Load read-only slot -> provider/upstream/canonical metadata from model catalogs."""
    root = catalogs_dir or Path("catalogs")
    index: dict[str, dict[str, str]] = {}
    payload, err = load_catalog_payload(root / "models.json")
    if err is None and isinstance(payload, Mapping) and isinstance(payload.get("models"), list):
        for entry in payload["models"]:
            if isinstance(entry, Mapping):
                mid = _text(entry.get("model_id"))
                _add_slot_meta(
                    index,
                    mid,
                    _text(entry.get("provider")),
                    _text(entry.get("upstream_model")),
                    canonical_slot_id=mid,
                )
        for legacy_id, canonical_id in build_legacy_slot_alias_map(payload).items():
            cmeta = index.get(canonical_id, {})
            _add_slot_meta(
                index,
                legacy_id,
                cmeta.get("provider", ""),
                cmeta.get("upstream_model", ""),
                canonical_slot_id=canonical_id,
                only_missing=True,
            )
    retired_path = root / "models_retired.json"
    if retired_path.is_file():
        retired_payload, retired_err = load_catalog_payload(retired_path)
        if (
            retired_err is None
            and isinstance(retired_payload, Mapping)
            and isinstance(retired_payload.get("retired_models"), list)
        ):
            for entry in retired_payload["retired_models"]:
                if isinstance(entry, Mapping):
                    _add_slot_meta(
                        index,
                        _text(entry.get("slot_id") or entry.get("model_id")),
                        _text(entry.get("provider")),
                        _text(entry.get("upstream_model")),
                        only_missing=True,
                    )
    return index


def resolve_canonical_slot(
    slot_id: str,
    model_slot_index: Mapping[str, Mapping[str, str]] | None,
    slot_alias_map: Mapping[str, str] | None = None,
    *,
    unspecified: str = "unspecified",
) -> str:
    """Resolve ``slot_id`` through explicit aliases or ``model_slot_index`` canonical mappings."""
    if not slot_id or slot_id == unspecified:
        return slot_id
    if isinstance(slot_alias_map, Mapping) and (mapped := _text(slot_alias_map.get(slot_id))):
        return mapped
    if isinstance(model_slot_index, Mapping) and (
        mapped := _text(_mapping(model_slot_index.get(slot_id)).get("canonical_slot_id"))
    ):
        return mapped
    return slot_id
