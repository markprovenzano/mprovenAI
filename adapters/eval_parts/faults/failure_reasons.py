"""Concrete root-cause failure classification and scoreboard issue formatting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.budget import VALID_HALT_CONDITIONS
from adapters.eval_parts.faults.infra_faults import (
    BILLING_FAILURE_REASONS,
    classify_concrete_failure_reason,
    extract_rate_limit_metadata,
    format_rate_limit_reason,
)
from adapters.eval_parts.faults.quarantine import is_unreachable_error, slot_quarantine_state
from adapters.eval_parts.scheduling.exploration_pools import (
    format_issue_detail,
    format_slot_with_model,
)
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

RATE_LIMIT_STATUS_CODE = 429

BILLING_REQUIRED_STATUS_CODE = 402


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _status_code(err: Mapping[str, Any]) -> int | None:
    for key in ("status_code", "last_http_status", "http_status"):
        code = err.get(key)
        if isinstance(code, int) and not isinstance(code, bool) and code > 0:
            return int(code)
    return None


def _format_http_code_reason(
    code: int,
    fid: str,
    redacted_detail: str,
    *,
    retry_after: int | None = None,
    quota_source: str | None = None,
) -> str:
    if code == BILLING_REQUIRED_STATUS_CODE:
        return "HTTP 402 (billing_tier_unavailable)"
    if fid in BILLING_FAILURE_REASONS:
        suffix = f": {redacted_detail}" if redacted_detail else ""
        return f"HTTP {code} (billing_tier_unavailable){suffix}"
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
        return None, "connection_refused"
    code = _status_code(err)
    fid = str(err.get("failure_id") or "").strip()
    detail = str(err.get("detail") or err.get("message") or "").strip()
    redacted = (
        extract_http_error_detail(detail, max_chars=DEFAULT_ERROR_DETAIL_MAX_CHARS)
        if detail
        else ""
    )
    if code is not None:
        retry_after, quota_source = (
            extract_rate_limit_metadata(part) if code == RATE_LIMIT_STATUS_CODE else (None, None)
        )
        return code, _format_http_code_reason(
            code, fid, redacted, retry_after=retry_after, quota_source=quota_source
        )
    return None, fid or (redacted or None)


def specific_part_reason(part: Any) -> str | None:
    """Return a concrete root-cause failure label for a failed drafter or checker part."""
    if not isinstance(part, Mapping):
        return None
    if is_unreachable_error(part):
        return "connection_refused"
    err = _as_map(part.get("error"))
    if not err:
        return "model_unavailable" if part.get("status") == "error" else None
    raw_fid = str(err.get("failure_id") or "").strip()
    detail = str(err.get("detail") or err.get("message") or "").strip()
    attr_fc = _as_map(part.get("fault_attribution")).get("fault_class")
    fc = str(err.get("fault_class") or attr_fc or "").strip()
    classified = classify_concrete_failure_reason(
        status_code=_status_code(err), failure_id=raw_fid, detail=detail, fault_class=fc
    )
    return classified or ("model_unavailable" if part.get("status") == "error" else None)


def _checker_verdict_reason(checker: Mapping[str, Any]) -> str | None:
    parsed = _as_map(checker.get("parsed_json"))
    if not parsed:
        return None
    pairs = (
        ("blocking_gate_ids", "gate_rejected"),
        ("scope_violations", "scope_violation"),
        ("unverified_claims", "unverified_claim"),
        ("mismatches", "disagreement_flagged"),
    )
    for key, label in pairs:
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
        return "billing_tier_unavailable" if billing_required else "rate_limit_exceeded"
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


def _format_billing_or_refined_issue(
    raw: str, code: Any, last_err: str, fault_class: str
) -> str | None:
    if raw in BILLING_FAILURE_REASONS or code == BILLING_REQUIRED_STATUS_CODE:
        return (
            "billing_tier_unavailable (http_402)"
            if code == BILLING_REQUIRED_STATUS_CODE
            else "billing_tier_unavailable"
        )
    if raw in {"", "model_unavailable"}:
        int_code = code if isinstance(code, int) and not isinstance(code, bool) else None
        return classify_concrete_failure_reason(
            status_code=int_code, failure_id=raw or None, detail=last_err, fault_class=fault_class
        )
    return None


def format_scoreboard_issue(stats: Mapping[str, Any]) -> str:
    """Format the scoreboard Issue column with specific root-cause and fault-class labels."""
    raw, code = str(stats.get("failure_reason") or "").strip(), stats.get("last_http_status")
    last_err = str(stats.get("last_error_reason") or "").strip()
    fc = str(stats.get("fault_class") or "").strip().upper()
    cool = {
        "SKIPPED_SLOT_TIMEOUT_COOLING": "skipped_slot_timeout_cooling",
        "SKIPPED_POOL_COOLING": "skipped_pool_cooling",
    }
    if (mapped := cool.get(fc)) or (mapped := raw if raw in cool.values() else None):
        return mapped
    if fc == FAULT_UPSTREAM_ACCESS_GATE or raw == "access_gated":
        return f"access_gated (http_{code})" if isinstance(code, int) else "access_gated"
    if fc in INTERNAL_FAULT_CLASSES or fc == FAULT_UPSTREAM_PROVIDER:
        return f"{fc.lower()} (http_{code})" if isinstance(code, int) else fc
    if refined := _format_billing_or_refined_issue(raw, code, last_err, fc):
        return refined
    return "gate_rejected" if raw == "blocked" else (raw or "-")


def _err_failure_id(err: Mapping[str, Any]) -> str | None:
    raw_fid = str(err.get("failure_id") or "").strip()
    detail = str(err.get("detail") or err.get("message") or "").strip()
    code = err.get("status_code")
    int_code = code if isinstance(code, int) and not isinstance(code, bool) else None
    if (
        raw_fid in BILLING_FAILURE_REASONS
        or int_code == BILLING_REQUIRED_STATUS_CODE
        or is_billing_exhaustion_error(detail, status_code=int_code)
    ):
        return "billing_required"
    if int_code == RATE_LIMIT_STATUS_CODE:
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


def _ok_rubric_reason(bench: bool | None, screen: bool | None) -> str | None:
    return "rubric_failed" if (bench is False or screen is False) else None


def trajectory_failure_reason(  # noqa: PLR0913
    status: str,
    agreement: str,
    failure_ids: Sequence[str],
    ok_gate: bool,
    *,
    status_code: int | None = None,
    error_detail: str | None = None,
    fault_class: str | None = None,
    explicit_reason: str | None = None,
    benchmark_passed: bool | None = None,
    screen_passed: bool | None = None,
) -> str | None:
    """Extract a concrete root-cause failure reason from one offline RL trajectory record."""
    if status == "ok":
        return _ok_rubric_reason(benchmark_passed, screen_passed)
    pri = (
        *sorted(VALID_HALT_CONDITIONS),
        "budget_cap_reached",
        "billing_tier_unavailable",
        "billing_required",
        "rate_limit_exceeded",
    )
    if hit := next((t for t in pri if t in failure_ids), None):
        return "billing_tier_unavailable" if hit == "billing_required" else hit
    candidate = str(explicit_reason or (failure_ids[0] if failure_ids else "")).strip() or None
    refined = classify_concrete_failure_reason(
        status_code=status_code, failure_id=candidate, detail=error_detail, fault_class=fault_class
    )
    if refined:
        return refined
    if agreement == "disagreement_flagged":
        return "disagreement_flagged"
    return "audit_verdict_invalid" if ok_gate else "gate_rejected"


def fault_and_quarantine_findings(  # noqa: PLR0913
    slot_id: str, stats: Mapping[str, Any], *, reason: str, fault_class: str, last_err: str
) -> tuple[list[str], bool]:
    """Emit tagged fault-attribution, provider-fault, quarantine, and billing findings."""
    findings: list[str] = []
    billing_hits = int(stats.get("billing_required_hits") or 0)
    is_internal = fault_class in INTERNAL_FAULT_CLASSES
    is_provider_fault = fault_class == FAULT_UPSTREAM_PROVIDER
    is_access_gate = fault_class == FAULT_UPSTREAM_ACCESS_GATE or reason == "access_gated"
    is_billing = billing_hits > 0 or reason in BILLING_FAILURE_REASONS
    quarantined, _ = slot_quarantine_state(stats, slot_id=slot_id)
    detail = f" ({last_err})" if last_err else ""
    if is_access_gate:
        findings.append(
            f"[{FAULT_UPSTREAM_ACCESS_GATE}] {slot_id}: provider terms acceptance or org access "
            f"required{detail}; accept provider terms before retrying."
        )
    if is_internal:
        findings.append(
            f"[{fault_class}] {slot_id}: control/sibling probes classified failure as "
            f"{fault_class}{detail}; tune request parameters or routing instead of retiring."
        )
    if is_provider_fault:
        pdet = detail or f" ({reason})"
        findings.append(
            f"[{FAULT_UPSTREAM_PROVIDER}] {slot_id}: upstream provider fault{pdet}; "
            "retain slot and retry after provider recovery."
        )
    if quarantined and not (is_provider_fault or is_access_gate):
        qdet = f"; {last_err}" if last_err and last_err != reason else ""
        findings.append(
            f"[QUARANTINED] {slot_id}: recorded unavailable/missing model outcomes "
            f"({reason}{qdet}); quarantined at zero weight until --probe-quarantined or "
            "retirement in catalogs/models_retired.json."
        )
    if is_billing:
        findings.append(
            f"[BILLING_REQUIRED] {slot_id}: recorded {max(1, billing_hits)} HTTP 402 billing "
            "response(s); pause this slot in catalogs/models/ or route to free-tier/local slots."
        )
    return findings, is_billing


def _is_rate_limit_detail_text(text: str) -> bool:
    low = text.lower()
    return any(
        tok in low
        for tok in (
            "429",
            "rate_limit",
            "rate limit",
            "too many requests",
            "quota_source=",
            "retry_after=",
        )
    )


def top_rate_limit_detail(bucket_runs: Sequence[Mapping[str, Any]]) -> str | None:
    """Return rate-limit-specific metadata from rate-limited runs, excluding unrelated reasons."""
    detail: str | None = None
    for run in bucket_runs:
        if run.get("fault_owner") == "checker":
            continue
        is_rl = (
            bool(run.get("rate_limited"))
            or run.get("last_http_status") == RATE_LIMIT_STATUS_CODE
            or str(run.get("failure_reason") or "").strip() == "rate_limit_exceeded"
        )
        if not is_rl:
            continue
        raw_err = str(run.get("last_error_reason") or "").strip()
        if raw_err and _is_rate_limit_detail_text(raw_err):
            detail = raw_err
            continue
        retry_after, qsrc = extract_rate_limit_metadata(run)
        if retry_after is None:
            raw_ra = run.get("retry_after_seconds")
            if isinstance(raw_ra, int) and not isinstance(raw_ra, bool) and raw_ra >= 0:
                retry_after = raw_ra
        qsrc = qsrc or (str(run.get("quota_source") or "").strip() or None)
        parts = [
            *([f"retry_after={retry_after}s"] if retry_after is not None else []),
            *([f"quota_source={qsrc}"] if qsrc else []),
        ]
        detail = f"rate_limit_exceeded; {', '.join(parts)}" if parts else "rate_limit_exceeded"
    return detail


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


__all__ = [
    "BILLING_REQUIRED_STATUS_CODE",
    "RATE_LIMIT_STATUS_CODE",
    "classify_concrete_failure_reason",
    "classify_specific_failure_reason",
    "extract_http_diagnostics",
    "fault_and_quarantine_findings",
    "format_issue_detail",
    "format_scoreboard_issue",
    "format_slot_with_model",
    "part_failure_id",
    "specific_part_reason",
    "top_observed_error",
    "top_rate_limit_detail",
    "trajectory_failure_reason",
]
