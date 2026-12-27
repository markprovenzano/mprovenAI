"""Specific root-cause failure classification and HTTP error extraction for eval sweeps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.budget import VALID_HALT_CONDITIONS
from adapters.model_check_parts.fault_attribution import (
    FAULT_UPSTREAM_ACCESS_GATE,
    FAULT_UPSTREAM_PROVIDER,
    INTERNAL_FAULT_CLASSES,
)
from adapters.quota_parts.admission_policy import is_billing_exhaustion_error
from adapters.transport_parts.status import (
    DEFAULT_ERROR_DETAIL_MAX_CHARS,
    extract_http_error_detail,
)

from .infra_faults import (
    extract_rate_limit_metadata,
    format_rate_limit_reason,
)
from .quarantine import is_unreachable_error

RATE_LIMIT_STATUS_CODE = 429
BILLING_REQUIRED_STATUS_CODE = 402
_HTTP_TIMEOUT_CODES: frozenset[int] = frozenset({408, 504})


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _status_code(err: Mapping[str, Any]) -> int | None:
    code = err.get("status_code")
    return int(code) if isinstance(code, int) and not isinstance(code, bool) and code > 0 else None


def _format_http_code_reason(
    code: int,
    fid: str,
    redacted_detail: str,
    *,
    retry_after: int | None = None,
    quota_source: str | None = None,
) -> str:
    if code == BILLING_REQUIRED_STATUS_CODE:
        return "HTTP 402 (billing_required)"
    if fid == "billing_required":
        suffix = f": {redacted_detail}" if redacted_detail else ""
        return f"HTTP {code} (billing_required){suffix}"
    if code == RATE_LIMIT_STATUS_CODE:
        return format_rate_limit_reason(redacted_detail, retry_after, quota_source)
    if redacted_detail:
        return f"HTTP {code}: {redacted_detail}"
    return f"HTTP {code} ({fid})" if fid else f"HTTP {code}"


def extract_http_diagnostics(part: Any) -> tuple[int | None, str | None]:
    """Return ``(http_status, readable_error_reason)`` for one role report."""
    err = _as_map(_as_map(part).get("error"))
    if not err:
        return None, None
    if is_unreachable_error(part):
        return None, "endpoint_unreachable"
    code = _status_code(err)
    fid = str(err.get("failure_id") or "").strip()
    detail = str(err.get("detail") or err.get("message") or "").strip()
    redacted_detail = (
        extract_http_error_detail(detail, max_chars=DEFAULT_ERROR_DETAIL_MAX_CHARS)
        if detail
        else ""
    )
    if code is not None:
        retry_after, quota_source = (
            extract_rate_limit_metadata(part) if code == RATE_LIMIT_STATUS_CODE else (None, None)
        )
        return code, _format_http_code_reason(
            code, fid, redacted_detail, retry_after=retry_after, quota_source=quota_source
        )
    return None, fid or (redacted_detail or None)


def _status_reason(code: int) -> str:
    if code == BILLING_REQUIRED_STATUS_CODE:
        return "billing_required"
    if code == RATE_LIMIT_STATUS_CODE:
        return "rate_limit_exceeded"
    return "provider_timeout" if code in _HTTP_TIMEOUT_CODES else f"http_{code}"


_EXPLICIT_PART_REASONS: frozenset[str] = frozenset(
    {"internal_param_error", "internal_routing_error", "internal_adapter_error", "access_gated"}
)


def specific_part_reason(part: Any) -> str | None:
    """Return a specific failure label for a failed drafter or checker part."""
    if not isinstance(part, Mapping):
        return None
    err = _as_map(part.get("error"))
    if not err or is_unreachable_error(part):
        return (
            "endpoint_unreachable"
            if (is_unreachable_error(part) or part.get("status") == "error")
            else None
        )
    raw_fid = str(err.get("failure_id") or "").strip()
    detail = str(err.get("detail") or err.get("message") or "").strip()
    if raw_fid == "billing_required" or is_billing_exhaustion_error(detail):
        return "billing_required"
    if raw_fid in _EXPLICIT_PART_REASONS:
        return raw_fid
    code = _status_code(err)
    return (
        _status_reason(code)
        if code is not None
        else (raw_fid or ("endpoint_unreachable" if part.get("status") == "error" else None))
    )


def _verdict_list_reasons() -> tuple[tuple[str, str], ...]:
    return (
        ("blocking_gate_ids", "gate_rejected"),
        ("scope_violations", "scope_violation"),
        ("unverified_claims", "unverified_claim"),
        ("mismatches", "disagreement_flagged"),
    )


def _checker_verdict_reason(checker: Mapping[str, Any]) -> str | None:
    parsed = _as_map(checker.get("parsed_json"))
    if not parsed:
        return None
    for key, label in _verdict_list_reasons():
        if isinstance(parsed.get(key), list) and parsed[key]:
            return label
    verdict = str(parsed.get("verdict") or "").strip().lower()
    return {"blocked": "gate_rejected", "changes_requested": "disagreement_flagged"}.get(verdict)


def _gate_failure_reason(report: Mapping[str, Any]) -> str | None:
    gates = _as_map(report.get("gates"))
    if not gates or bool(gates.get("passed", True)):
        return None
    fids = gates.get("failure_ids")
    return (
        str(fids[0]).strip()
        if isinstance(fids, list) and fids and str(fids[0]).strip()
        else "gate_rejected"
    )


def _transport_or_gate_reason(
    report: Mapping[str, Any], *, rate_limited: bool, billing_required: bool
) -> str | None:
    if report.get("halted") and (halt_reason := str(report.get("halt_reason") or "").strip()):
        return halt_reason
    if billing_required or rate_limited:
        return "billing_required" if billing_required else "rate_limit_exceeded"
    for part in (report.get("drafter"), report.get("mismatch_checker")):
        if reason := specific_part_reason(part):
            return reason
    return _gate_failure_reason(report)


def classify_specific_failure_reason(
    report: Mapping[str, Any],
    *,
    verdict_valid: bool,
    rate_limited: bool,
    billing_required: bool = False,
) -> str | None:
    """Resolve the most specific root failure cause without emitting vague ``blocked``."""
    if primary := _transport_or_gate_reason(
        report, rate_limited=rate_limited, billing_required=billing_required
    ):
        return primary
    if not verdict_valid:
        return "audit_verdict_invalid"
    if verdict_reason := _checker_verdict_reason(_as_map(report.get("mismatch_checker"))):
        return verdict_reason
    agreement = str(report.get("agreement_status") or "").strip()
    return {"disagreement_flagged": "disagreement_flagged", "blocked": "gate_rejected"}.get(
        agreement
    )


def format_scoreboard_issue(stats: Mapping[str, Any]) -> str:
    """Format the scoreboard Issue column with specific root-cause and fault-class labels."""
    raw = str(stats.get("failure_reason") or "").strip()
    code = stats.get("last_http_status")
    fault_class = str(stats.get("fault_class") or "").strip().upper()
    cool_map = {
        "SKIPPED_SLOT_TIMEOUT_COOLING": "skipped_slot_timeout_cooling",
        "SKIPPED_POOL_COOLING": "skipped_pool_cooling",
    }
    if (mapped := cool_map.get(fault_class)) or (
        mapped := raw if raw in cool_map.values() else None
    ):
        return mapped
    if fault_class == FAULT_UPSTREAM_ACCESS_GATE or raw == "access_gated":
        return f"access_gated (http_{code})" if isinstance(code, int) else "access_gated"
    if fault_class in INTERNAL_FAULT_CLASSES or fault_class == FAULT_UPSTREAM_PROVIDER:
        return f"{fault_class.lower()} (http_{code})" if isinstance(code, int) else fault_class
    if raw == "billing_required" or code == BILLING_REQUIRED_STATUS_CODE:
        return "http_402"
    if raw == "model_unavailable" and isinstance(code, int) and not isinstance(code, bool):
        return f"http_{code}"
    return "gate_rejected" if raw == "blocked" else (raw or "-")


def format_slot_with_model(slot_id: str, upstream_model: str | None) -> str:
    """Format ``slot_id (upstream_model)`` matching ``doctor`` without doubling variants."""
    clean_slot = slot_id.strip()
    clean_up = upstream_model.strip() if isinstance(upstream_model, str) else ""
    if not clean_up or clean_up == clean_slot or f"[{clean_up}]" in clean_slot:
        return clean_slot
    return f"{clean_slot} ({clean_up})"


def _err_failure_id(err: Mapping[str, Any]) -> str | None:
    raw_fid = str(err.get("failure_id") or "").strip()
    detail = str(err.get("detail") or err.get("message") or "").strip()
    code = err.get("status_code")
    if (
        raw_fid == "billing_required"
        or code == BILLING_REQUIRED_STATUS_CODE
        or is_billing_exhaustion_error(detail)
    ):
        return "billing_required"
    if code == RATE_LIMIT_STATUS_CODE:
        return "rate_limit_exceeded"
    return raw_fid or ("model_unavailable" if code is not None else None)


def part_failure_id(part: Any) -> str | None:
    """Return the normalized catalog failure_id for one role report."""
    if not isinstance(part, Mapping):
        return None
    if is_unreachable_error(part):
        return "endpoint_unreachable"
    if isinstance(err := part.get("error"), Mapping) and (fid := _err_failure_id(err)):
        return fid
    return "model_unavailable" if part.get("status") == "error" else None


def trajectory_failure_reason(
    status: str, agreement: str, failure_ids: Sequence[str], ok_gate: bool
) -> str | None:
    """Extract a specific failure reason from one offline RL trajectory record."""
    if status == "ok":
        return None
    pri = (
        *sorted(VALID_HALT_CONDITIONS),
        "budget_cap_reached",
        "billing_required",
        "rate_limit_exceeded",
    )
    if hit := next((t for t in pri if t in failure_ids), None):
        return hit
    if failure_ids:
        return str(failure_ids[0])
    if agreement == "disagreement_flagged":
        return "disagreement_flagged"
    return "audit_verdict_invalid" if ok_gate else "gate_rejected"


def format_issue_detail(reason: str, fault_class: str, last_err: str) -> str:
    """Format concise inline issue context including ``fault_class`` and redacted error detail."""
    bits = [f"top issue: {reason}"]
    if fault_class:
        bits.append(f"fault_class: {fault_class}")
    if last_err and last_err != reason:
        bits.append(f"detail: {last_err}")
    return "; ".join(bits)


def fault_and_quarantine_findings(  # noqa: PLR0913
    slot_id: str, stats: Mapping[str, Any], *, reason: str, fault_class: str, last_err: str
) -> tuple[list[str], bool]:
    """Emit tagged fault-attribution, provider-fault, quarantine, and billing findings."""
    findings: list[str] = []
    pass_rate, rate_hits = (
        float(stats.get("pass_rate") or 0.0),
        int(stats.get("rate_limit_hits") or 0),
    )
    billing_hits = int(stats.get("billing_required_hits") or 0)
    is_internal = fault_class in INTERNAL_FAULT_CLASSES
    is_provider_fault = fault_class == FAULT_UPSTREAM_PROVIDER
    is_access_gate = fault_class == FAULT_UPSTREAM_ACCESS_GATE or reason == "access_gated"
    is_billing = billing_hits > 0 or reason == "billing_required"
    is_quarantined = not (is_internal or is_provider_fault or is_access_gate) and (
        int(stats.get("dead_model_hits") or 0) > 0
        or (
            reason == "model_unavailable"
            and pass_rate == 0.0
            and rate_hits == 0
            and int(stats.get("transient_error_hits") or 0) == 0
        )
    )
    if is_access_gate:
        detail = f" ({last_err})" if last_err else ""
        findings.append(
            f"[{FAULT_UPSTREAM_ACCESS_GATE}] {slot_id}: provider terms acceptance or org access "
            f"required{detail}; accept provider terms before retrying."
        )
    if is_internal:
        detail = f" ({last_err})" if last_err else ""
        findings.append(
            f"[{fault_class}] {slot_id}: control/sibling probes classified failure as "
            f"{fault_class}{detail}; tune request parameters or routing instead of retiring."
        )
    if is_provider_fault:
        detail = f" ({last_err})" if last_err else f" ({reason})"
        findings.append(
            f"[{FAULT_UPSTREAM_PROVIDER}] {slot_id}: upstream provider fault{detail}; "
            "retain slot and retry after provider recovery."
        )
    if is_quarantined:
        detail = f"; {last_err}" if last_err and last_err != reason else ""
        findings.append(
            f"[QUARANTINED] {slot_id}: recorded unavailable/missing model outcomes "
            f"({reason}{detail}); quarantined at zero weight until --probe-quarantined or "
            "retirement in catalogs/models_retired.json."
        )
    if is_billing:
        findings.append(
            f"[BILLING_REQUIRED] {slot_id}: recorded {max(1, billing_hits)} HTTP 402 billing "
            "response(s); pause this slot in catalogs/models/ or route to free-tier/local slots."
        )
    return findings, is_billing


def top_observed_error(bucket_runs: Sequence[Mapping[str, Any]]) -> tuple[int | None, str | None]:
    """Return the latest non-checker-fault ``(http_status, error_reason)`` observed in runs."""
    last_code, last_reason = None, None
    for run in bucket_runs:
        if run.get("fault_owner") == "checker":
            continue
        if isinstance(code := run.get("last_http_status"), int) and not isinstance(code, bool):
            last_code = code
        raw_err = run.get("last_error_reason") or run.get("failure_reason")
        if isinstance(raw_err, str) and raw_err.strip():
            last_reason = raw_err.strip()
    return last_code, last_reason
