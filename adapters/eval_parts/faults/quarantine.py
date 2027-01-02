"""Dead-model classification, slot quarantine state, and feedback row builders."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.model_check_parts.fault_attribution import is_non_chat_endpoint_error

DEAD_MODEL_STATUS_CODES: frozenset[int] = frozenset({404, 410})

TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})

_HTTP_SERVER_ERROR_MIN = 500

_AUTH_OR_BILLING_CODES: frozenset[int] = frozenset({401, 402, 403})

UNREACHABLE_ERROR_MARKERS: tuple[str, ...] = (
    "winerror 10061",
    "connection refused",
    "connectionrefusederror",
    "actively refused",
    "endpoint_unreachable",
    "connection_refused",
    "ollama unreachable",
    "unreachable",
    "failed to establish a new connection",
    "errno 111",
    "econnrefused",
)

MISSING_MODEL_MARKERS: tuple[str, ...] = (
    "not found",
    "does not exist",
    "model_not_found",
    "http_404_not_found",
    "deprecated",
    "decommissioned",
    "no longer available",
    "unknown model",
)

_UNREACHABLE_MARKERS = UNREACHABLE_ERROR_MARKERS

_MISSING_MODEL_MARKERS = MISSING_MODEL_MARKERS

_VARIANT_QUARANTINE_REASONS: frozenset[str] = frozenset(
    {
        "internal_param_error",
        "http_404_not_found",
        "http_404",
        "http_410",
        "http_400_bad_request",
        "http_400",
        "model_unavailable",
    }
)

_BASE_DEAD_QUARANTINE_REASONS: frozenset[str] = frozenset(
    {"model_unavailable", "http_404", "http_404_not_found", "http_410"}
)


def _error_map(part: Any) -> Mapping[str, Any]:
    if not isinstance(part, Mapping):
        return {}
    err = part.get("error")
    return err if isinstance(err, Mapping) else {}


def _error_detail(err: Mapping[str, Any]) -> str:
    return str(err.get("detail") or err.get("message") or "").lower()


def is_unreachable_error(part: Any) -> bool:
    """Return True when an error reflects an offline or connection-refused endpoint."""
    err = _error_map(part)
    if not err:
        return False
    fid = str(err.get("failure_id") or "").strip()
    if fid in {"secret_unavailable", "checker_unavailable"} or fid.startswith("checker:"):
        return False
    if fid in {"endpoint_unreachable", "connection_refused"}:
        return True
    code = err.get("status_code")
    if isinstance(code, int) and not isinstance(code, bool):
        return False
    detail = _error_detail(err)
    if any(m in detail for m in ("endpoint_secret_vars", "vault is locked", "secret_resolver")):
        return False
    return any(marker in detail for marker in _UNREACHABLE_MARKERS)


def is_transient_error(part: Any) -> bool:
    """Return True for transient 429, timeout, unreachable, or 5xx errors warranting cooldown."""
    err = _error_map(part)
    code = err.get("status_code")
    fid = str(err.get("failure_id") or "").strip()
    if (
        isinstance(code, int)
        and not isinstance(code, bool)
        and (code in TRANSIENT_STATUS_CODES or code >= _HTTP_SERVER_ERROR_MIN)
    ):
        return True
    return fid in {
        "rate_limit_exceeded",
        "provider_timeout",
        "request_timeout",
        "endpoint_unreachable",
        "connection_refused",
        "upstream_503_overloaded",
    } or (is_unreachable_error(part))


_NON_DEAD_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "INTERNAL_PARAM",
        "INTERNAL_ROUTING",
        "INTERNAL_ADAPTER",
        "SKIPPED_BY_MODALITY",
        "SKIPPED_POOL_COOLING",
        "SKIPPED_SLOT_TIMEOUT_COOLING",
        "SKIPPED_BUDGET_CAP",
        "UPSTREAM_PROVIDER_FAULT",
        "UPSTREAM_ACCESS_GATE",
    }
)

_INTERNAL_FAILURE_IDS: frozenset[str] = frozenset(
    {
        "internal_param_error",
        "internal_routing_error",
        "internal_adapter_error",
        "access_gated",
        "skipped_by_modality",
        "secret_unavailable",
        "checker_unavailable",
        "distinct_model_family_violation",
    }
)

_NON_QUARANTINE_REASONS: frozenset[str] = frozenset(
    {
        "endpoint_unreachable",
        "connection_refused",
        "secret_unavailable",
        "checker_unavailable",
        "distinct_model_family_violation",
    }
)


def _fault_class_from_part(part: Any, err: Mapping[str, Any]) -> str:
    fc = str(err.get("fault_class") or "").strip().upper()
    if fc:
        return fc
    attr = part.get("fault_attribution") if isinstance(part, Mapping) else None
    return str(attr.get("fault_class") or "").strip().upper() if isinstance(attr, Mapping) else ""


def is_dead_model_error(part: Any) -> bool:
    """Return True for HTTP 404/410 or missing-model failures warranting quarantine."""
    if isinstance(part, Mapping) and (
        part.get("fault_role") == "checker" or part.get("fault_owner") == "checker"
    ):
        return False
    err = _error_map(part)
    fid = str(err.get("failure_id") or "").strip()
    if (
        not err
        or is_unreachable_error(part)
        or fid in _INTERNAL_FAILURE_IDS
        or fid.startswith("checker:")
        or _fault_class_from_part(part, err) in _NON_DEAD_FAULT_CLASSES
        or is_non_chat_endpoint_error(_error_detail(err))
    ):
        return False
    code = err.get("status_code")
    if isinstance(code, int) and not isinstance(code, bool):
        if code in DEAD_MODEL_STATUS_CODES:
            return True
        if (
            code in _AUTH_OR_BILLING_CODES
            or code in TRANSIENT_STATUS_CODES
            or code >= _HTTP_SERVER_ERROR_MIN
        ):
            return False
    if fid not in {"model_unavailable", "http_404", "http_404_not_found", "http_410"}:
        return False
    return any(marker in _error_detail(err) for marker in _MISSING_MODEL_MARKERS)


def is_variant_slot_key(slot_id: str) -> bool:
    """Return True when ``slot_id`` identifies a bracket-scoped variant slug."""
    clean = slot_id.strip()
    return "[" in clean and clean.endswith("]")


def slot_quarantine_state(
    stats: Mapping[str, Any], *, slot_id: str | None = None
) -> tuple[bool, str | None]:
    """Return ``(quarantined, reason)`` for one aggregated slot or variant summary bucket."""
    reason = str(stats.get("failure_reason") or "").strip()
    if (
        stats.get("fault_role") == "checker"
        or stats.get("fault_owner") == "checker"
        or reason in _NON_QUARANTINE_REASONS
        or reason.startswith("checker:")
    ):
        return False, None
    if int(stats.get("dead_model_hits") or 0) > 0:
        return True, (reason if reason in _BASE_DEAD_QUARANTINE_REASONS else "http_404_not_found")
    evaluable = int(stats.get("evaluable_runs", stats.get("runs")) or 0)
    if (
        evaluable <= 0
        or float(stats.get("pass_rate") or 0.0) > 0.0
        or int(stats.get("transient_error_hits") or 0) > 0
        or int(stats.get("rate_limit_hits") or 0) > 0
    ):
        return False, None
    eff_slot = str(slot_id or stats.get("slot_id") or "").strip()
    if reason in _BASE_DEAD_QUARANTINE_REASONS or (
        is_variant_slot_key(eff_slot) and reason in _VARIANT_QUARANTINE_REASONS
    ):
        return True, reason
    return False, None


def _is_quarantined_outcome(row: Any) -> bool:
    return isinstance(row, Mapping) and (
        bool(row.get("quarantined"))
        or str(row.get("health_status") or "").strip().lower() == "quarantined"
    )


def quarantined_slot_ids_from_feedback(feedback: Mapping[str, Any] | None) -> set[str]:
    """Collect quarantined slot IDs from a routing-feedback snapshot."""
    if not isinstance(feedback, Mapping):
        return set()
    raw = feedback.get("quarantined_slots")
    found = (
        {str(i).strip() for i in raw if str(i).strip()}
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes)
        else set()
    )
    if isinstance(outcomes := feedback.get("slot_outcomes"), Mapping):
        found.update(str(s).strip() for s, r in outcomes.items() if _is_quarantined_outcome(r))
    return {s for s in found if s}


def exclude_quarantined_defaults(
    slots: list[str],
    quarantined: set[str],
    explicit_union: Sequence[str],
    *,
    probe_quarantined: bool,
) -> list[str]:
    """Skip quarantined slots on routine sweeps unless probed or explicitly selected."""
    if probe_quarantined or explicit_union or not quarantined:
        return slots
    return [slot_id for slot_id in slots if slot_id not in quarantined]


def _stat_i(stats: Mapping[str, Any], key: str) -> int:
    v = stats.get(key)
    return max(0, int(v)) if isinstance(v, int | float) and not isinstance(v, bool) else 0


def _stat_f(stats: Mapping[str, Any], key: str) -> float:
    v = stats.get(key)
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def _slot_usage_row(
    slot_id: str, counts: tuple[int, int, int, int, int], flags: tuple[float, bool, float, str]
) -> dict[str, Any]:
    runs, in_tok, out_tok, rate_hits, billing_hits = counts
    pass_rate, is_q, weight, health = flags
    return {
        "model_id": slot_id,
        "requests": runs,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "pass_rate": pass_rate,
        "rate_limit_hits": rate_hits,
        "rate_limited": rate_hits > 0,
        "billing_required_hits": billing_hits,
        "billing_required": billing_hits > 0 or health == "billing_required",
        "quarantined": is_q,
        "routing_weight": weight,
        "health_status": health,
    }


_FEEDBACK_PASSTHRU_KEYS: tuple[str, ...] = (
    "warm_p50_ms",
    "cold_load_p50_ms",
    "cold_load_overhead_ms",
    "cost_per_verified_success_usd",
    "upstream_model",
    "failure_reason",
    "fault_class",
    "last_http_status",
    "last_error_reason",
    "last_failure_at_utc",
    "last_success_at_utc",
)


def _slot_outcome_row(
    slot_id: str,
    raw_stats: Mapping[str, Any],
    counts: tuple[int, int, int, int],
    meta: tuple[float, bool, str | None, float, str],
) -> dict[str, Any]:
    runs, rate_hits, billing_hits, dead_hits = counts
    pass_rate, is_q, quarantine_reason, weight, health = meta
    return {
        "model_id": slot_id,
        "sample_count": runs,
        "pass_rate": pass_rate,
        "verdict_compliance_rate": _stat_f(raw_stats, "verdict_compliance_rate"),
        "median_latency_ms": _stat_f(raw_stats, "median_latency_ms"),
        "warm_runs": _stat_i(raw_stats, "warm_runs"),
        "cold_load_runs": _stat_i(raw_stats, "cold_load_runs"),
        "avg_output_tokens": _stat_f(raw_stats, "avg_output_tokens"),
        "avg_reward": _stat_f(raw_stats, "avg_reward"),
        "rate_limit_hits": rate_hits,
        "rate_limited": rate_hits > 0,
        "billing_required_hits": billing_hits,
        "billing_required": billing_hits > 0 or health == "billing_required",
        "dead_model_hits": dead_hits,
        "quarantined": is_q,
        "quarantine_reason": quarantine_reason,
        "routing_weight": weight,
        "health_status": health,
        "estimated_cost_usd": _stat_f(raw_stats, "estimated_cost_usd"),
        "on_pareto_frontier": bool(raw_stats.get("on_pareto_frontier")),
        **{k: raw_stats.get(k) for k in _FEEDBACK_PASSTHRU_KEYS},
    }


def build_slot_feedback_rows(
    slot_id: str,
    raw_stats: Mapping[str, Any],
    *,
    health: str,
    quarantined: bool,
    quarantine_reason: str | None,
) -> tuple[dict[str, Any], dict[str, Any], tuple[int, int, int]]:
    """Build ``(slot_outcome, observed_usage_row, (runs, in_tok, out_tok))``."""
    runs, in_tok, out_tok = (
        _stat_i(raw_stats, "runs"),
        _stat_i(raw_stats, "total_input_tokens"),
        _stat_i(raw_stats, "total_output_tokens"),
    )
    rate_hits, billing_hits, dead_hits = (
        _stat_i(raw_stats, "rate_limit_hits"),
        _stat_i(raw_stats, "billing_required_hits"),
        _stat_i(raw_stats, "dead_model_hits"),
    )
    pass_rate = _stat_f(raw_stats, "pass_rate")
    is_q = health == "quarantined" or quarantined
    weight = 0.0 if is_q else round(pass_rate, 4)
    outcome = _slot_outcome_row(
        slot_id,
        raw_stats,
        (runs, rate_hits, billing_hits, dead_hits),
        (pass_rate, is_q, quarantine_reason, weight, health),
    )
    usage = _slot_usage_row(
        slot_id,
        (runs, in_tok, out_tok, rate_hits, billing_hits),
        (pass_rate, is_q, weight, health),
    )
    return outcome, usage, (runs, in_tok, out_tok)


__all__ = [
    "DEAD_MODEL_STATUS_CODES",
    "MISSING_MODEL_MARKERS",
    "TRANSIENT_STATUS_CODES",
    "UNREACHABLE_ERROR_MARKERS",
    "build_slot_feedback_rows",
    "exclude_quarantined_defaults",
    "is_dead_model_error",
    "is_transient_error",
    "is_unreachable_error",
    "is_variant_slot_key",
    "quarantined_slot_ids_from_feedback",
    "slot_quarantine_state",
]
