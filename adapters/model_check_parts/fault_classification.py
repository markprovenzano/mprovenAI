"""Pure fault-classification rules mapping control and sibling probes to root causes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.contract_parts.modality_metadata import (
    is_access_gate_error,
    is_non_chat_endpoint_error,
    load_access_gate_error_patterns,
    load_non_chat_endpoint_error_patterns,
)
from adapters.transport_parts.constants import HTTP_NOT_FOUND, HTTP_TOO_MANY_REQUESTS

FAULT_INTERNAL_PARAM = "INTERNAL_PARAM"
FAULT_INTERNAL_ROUTING = "INTERNAL_ROUTING"
FAULT_INTERNAL_ADAPTER = "INTERNAL_ADAPTER"
FAULT_UPSTREAM_DEPRECATED = "UPSTREAM_MODEL_DEPRECATED"
FAULT_UPSTREAM_PROVIDER = "UPSTREAM_PROVIDER_FAULT"
FAULT_UPSTREAM_ACCESS_GATE = "UPSTREAM_ACCESS_GATE"
FAULT_SKIPPED_BY_MODALITY = "SKIPPED_BY_MODALITY"
FAULT_SKIPPED_COOLING = "SKIPPED_POOL_COOLING"
FAULT_SKIPPED_BUDGET = "SKIPPED_BUDGET_CAP"

INTERNAL_FAULT_CLASSES: frozenset[str] = frozenset(
    {FAULT_INTERNAL_PARAM, FAULT_INTERNAL_ROUTING, FAULT_INTERNAL_ADAPTER}
)
FAULT_FAILURE_IDS: dict[str, str] = {
    FAULT_INTERNAL_PARAM: "internal_param_error",
    FAULT_INTERNAL_ROUTING: "internal_routing_error",
    FAULT_INTERNAL_ADAPTER: "internal_adapter_error",
    FAULT_UPSTREAM_ACCESS_GATE: "access_gated",
    FAULT_SKIPPED_BY_MODALITY: "skipped_by_modality",
}
_MISSING_MARKERS: tuple[str, ...] = (
    "not found",
    "does not exist",
    "model_not_found",
    "deprecated",
    "decommissioned",
    "unknown model",
)
_DEGRADED_PROVIDER_MARKERS: tuple[str, ...] = (
    "degraded function",
    "function cannot be invoked",
    "service degraded",
    "temporarily degraded",
    "backend degraded",
    "service unavailable",
    "overloaded",
    "upstream error",
    "provider error",
)


def is_provider_degraded(text: str) -> bool:
    """Return True when ``text`` matches upstream provider degradation signals."""
    lowered = text.lower()
    return any(marker in lowered for marker in _DEGRADED_PROVIDER_MARKERS)


def _classify_without_sibling(
    orig_code: int, ctrl_code: Any, ctrl_detail: str, safe_detail: str
) -> tuple[str, str, str]:
    code = ctrl_code or orig_code
    if ctrl_code in {404, 410} or any(m in ctrl_detail for m in _MISSING_MARKERS):
        msg = (
            f"Minimal control probe failed (HTTP {code}); model unavailable. Detail: {safe_detail}"
        )
        return (FAULT_UPSTREAM_DEPRECATED, "model_unavailable", msg)
    if ctrl_code in {400, 422}:
        msg = (
            f"Minimal control probe returned HTTP {ctrl_code}; check adapter. Detail: {safe_detail}"
        )
        return (FAULT_INTERNAL_ADAPTER, FAULT_FAILURE_IDS[FAULT_INTERNAL_ADAPTER], msg)
    msg = f"Control probe hit provider error (HTTP {code}). Detail: {safe_detail}"
    return (FAULT_UPSTREAM_PROVIDER, "model_unavailable", msg)


def _classify_with_sibling(
    orig_code: int,
    ctrl_code: Any,
    ctrl_detail: str,
    safe_detail: str,
    sibling: Mapping[str, Any],
) -> tuple[str, str, str]:
    sib_code, code = sibling.get("status_code"), ctrl_code or orig_code
    if sibling.get("passed"):
        if ctrl_code in {404, 410} or any(m in ctrl_detail for m in _MISSING_MARKERS):
            msg = f"Sibling passed; target failed (HTTP {code}). Detail: {safe_detail}"
            return (FAULT_UPSTREAM_DEPRECATED, "model_unavailable", msg)
        msg = f"Sibling passed; target returned HTTP {code}. Detail: {safe_detail}"
        return (FAULT_INTERNAL_PARAM, FAULT_FAILURE_IDS[FAULT_INTERNAL_PARAM], msg)
    if sib_code == HTTP_NOT_FOUND:
        msg = f"Target and sibling hit HTTP 404; check endpoint_url. Detail: {safe_detail}"
        return (FAULT_INTERNAL_ROUTING, FAULT_FAILURE_IDS[FAULT_INTERNAL_ROUTING], msg)
    if sib_code in {400, 401, 403, 422}:
        msg = f"Target and sibling failed (HTTP {sib_code}); check adapter. Detail: {safe_detail}"
        return (FAULT_INTERNAL_ADAPTER, FAULT_FAILURE_IDS[FAULT_INTERNAL_ADAPTER], msg)
    fid = "rate_limit_exceeded" if sib_code == HTTP_TOO_MANY_REQUESTS else "model_unavailable"
    msg = f"Sibling hit transient status (HTTP {sib_code}); retain slot. Detail: {safe_detail}"
    return (FAULT_UPSTREAM_PROVIDER, fid, msg)


def classify_from_probes(
    orig_code: int,
    safe_detail: str,
    control: Mapping[str, Any],
    sibling: Mapping[str, Any] | None,
) -> tuple[str, str, str]:
    """Map control and optional sibling probes to ``(fault_class, failure_id, guidance)``."""
    if control.get("passed"):
        return (
            FAULT_INTERNAL_PARAM,
            FAULT_FAILURE_IDS[FAULT_INTERNAL_PARAM],
            f"Minimal 8-token control probe succeeded after HTTP {orig_code}; root cause is an "
            "optional request parameter (response_format, reasoning_effort, or top_k). Adjust "
            f"request parameters instead of retiring the model. Detail: {safe_detail}",
        )
    ctrl_code = control.get("status_code")
    ctrl_detail = str(control.get("detail") or safe_detail).lower()
    if (orig_code in {400, 404, 422} or ctrl_code in {400, 404, 422}) and (
        is_non_chat_endpoint_error(safe_detail) or is_non_chat_endpoint_error(ctrl_detail)
    ):
        code = ctrl_code or orig_code
        msg = (
            f"Model does not support chat completions (HTTP {code}); parked under "
            f"SKIPPED_BY_MODALITY for chat sweeps. Detail: {safe_detail}"
        )
        return (FAULT_SKIPPED_BY_MODALITY, "skipped_by_modality", msg)
    if (orig_code in {400, 403} or ctrl_code in {400, 403}) and (
        is_access_gate_error(safe_detail) or is_access_gate_error(ctrl_detail)
    ):
        code = ctrl_code or orig_code
        msg = (
            f"Provider requires terms acceptance or org access for this model (HTTP {code}); "
            f"accept provider terms before retrying. Detail: {safe_detail}"
        )
        return (FAULT_UPSTREAM_ACCESS_GATE, "access_gated", msg)
    if is_provider_degraded(ctrl_detail) or is_provider_degraded(safe_detail):
        code = ctrl_code or orig_code
        msg = (
            f"Upstream provider reported degraded state (HTTP {code}); retain slot. "
            f"Detail: {safe_detail}"
        )
        return (FAULT_UPSTREAM_PROVIDER, "model_unavailable", msg)
    if sibling is None:
        return _classify_without_sibling(orig_code, ctrl_code, ctrl_detail, safe_detail)
    return _classify_with_sibling(orig_code, ctrl_code, ctrl_detail, safe_detail, sibling)


__all__ = [
    "FAULT_FAILURE_IDS",
    "FAULT_INTERNAL_ADAPTER",
    "FAULT_INTERNAL_PARAM",
    "FAULT_INTERNAL_ROUTING",
    "FAULT_SKIPPED_BUDGET",
    "FAULT_SKIPPED_BY_MODALITY",
    "FAULT_SKIPPED_COOLING",
    "FAULT_UPSTREAM_ACCESS_GATE",
    "FAULT_UPSTREAM_DEPRECATED",
    "FAULT_UPSTREAM_PROVIDER",
    "INTERNAL_FAULT_CLASSES",
    "classify_from_probes",
    "is_access_gate_error",
    "is_non_chat_endpoint_error",
    "is_provider_degraded",
    "load_access_gate_error_patterns",
    "load_non_chat_endpoint_error_patterns",
]
