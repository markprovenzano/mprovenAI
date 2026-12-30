"""Fault attribution decision tree with bounded control and sibling probes."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import (
    AdapterTransportError,
    ModelInvocationRequest,
    SecretResolver,
    build_model_request_from_catalog,
    parse_secret_ref,
)
from adapters.transport import GenericCatalogModelAdapter, HttpTransportCallable
from adapters.transport_parts.constants import HTTP_OK_MAX, HTTP_OK_MIN
from adapters.transport_parts.endpoint_vars import scrub_resolved_secrets
from adapters.transport_parts.status import extract_http_error_detail
from adapters.transport_parts.urls import is_valid_http_endpoint

from .fault_classification import (
    FAULT_FAILURE_IDS,
    FAULT_INTERNAL_ADAPTER,
    FAULT_INTERNAL_PARAM,
    FAULT_INTERNAL_ROUTING,
    FAULT_SKIPPED_BUDGET,
    FAULT_SKIPPED_BY_MODALITY,
    FAULT_SKIPPED_COOLING,
    FAULT_UPSTREAM_ACCESS_GATE,
    FAULT_UPSTREAM_DEPRECATED,
    FAULT_UPSTREAM_PROVIDER,
    INTERNAL_FAULT_CLASSES,
    classify_from_probes,
    is_access_gate_error,
    is_non_chat_endpoint_error,
)
from .namespace import live_model_check
from .routing_signals import cooled_slot_ids

ATTRIBUTION_STATUS_CODES: frozenset[int] = frozenset({400, 404, 422})
DEFAULT_PROBE_BUDGET = 2
CONTROL_PROBE_MAX_TOKENS = 8
CONTROL_PROBE_TIMEOUT_CAP = 15  # safety-invariant: bounded 8-token control probe timeout

_PROBE_ERRORS = (
    AdapterTransportError,
    TimeoutError,
    ConnectionError,
    OSError,
    PermissionError,
    KeyError,
    ValueError,
    RuntimeError,
)


def build_minimal_control_payload(model_name: str) -> dict[str, Any]:
    """Build a minimal 8-token canonical payload stripping all optional parameters."""
    return {
        "model": model_name,
        "messages": [{"role": "user", "content": "Reply OK."}],
        "max_tokens": CONTROL_PROBE_MAX_TOKENS,
    }


def _catalog_models_list(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    if models_catalog is None:
        return []
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else list(models_catalog)
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def _healthy_ids_from_signals(
    usage_snapshot: Mapping[str, Any] | None,
    routing_feedback: Mapping[str, Any] | None,
) -> set[str]:
    found: set[str] = set()
    usage = usage_snapshot.get("models") if isinstance(usage_snapshot, Mapping) else None
    for row in usage if isinstance(usage, list) else ():
        if isinstance(row, Mapping) and str(row.get("health_status") or "") == "healthy":
            found.add(str(row.get("model_id") or "").strip())
    fb = routing_feedback.get("slot_outcomes") if isinstance(routing_feedback, Mapping) else None
    for mid, row in fb.items() if isinstance(fb, Mapping) else ():
        if (
            isinstance(row, Mapping)
            and row.get("health_status") == "healthy"
            and not row.get("quarantined")
        ):
            found.add(str(mid).strip())
    found.discard("")
    return found


def find_healthy_sibling_slot(
    slot: Mapping[str, Any],
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    usage_snapshot: Mapping[str, Any] | None = None,
    routing_feedback: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Find a configured non-paused sibling slot on the same provider, preferring healthy ones."""
    target_id = str(slot.get("model_id") or "").strip()
    target_prov = str(slot.get("provider") or "").strip().lower()
    target_up = str(slot.get("upstream_model") or "").strip().lower()
    if not target_prov:
        return None
    healthy = _healthy_ids_from_signals(usage_snapshot, routing_feedback)
    candidates: list[dict[str, Any]] = []
    for entry in _catalog_models_list(models_catalog):
        mid = str(entry.get("model_id") or "").strip()
        prov = str(entry.get("provider") or "").strip().lower()
        up = str(entry.get("upstream_model") or "").strip()
        ep = str(entry.get("endpoint_url") or "").strip()
        if not mid or mid == target_id or prov != target_prov:
            continue
        if str(entry.get("status") or "").strip().lower() == "paused":
            continue
        if not up or up.lower() == target_up or not is_valid_http_endpoint(ep):
            continue
        candidates.append(entry)
    if not candidates:
        return None
    candidates.sort(
        key=lambda e: (0 if str(e.get("model_id")) in healthy else 1, str(e["model_id"]))
    )
    return candidates[0]


def _run_minimal_probe(
    adapter: GenericCatalogModelAdapter,
    request: ModelInvocationRequest,
    *,
    secret_resolver: SecretResolver,
    http_transport: HttpTransportCallable | None,
) -> dict[str, Any]:
    """Execute one minimal 8-token control/sibling probe and return compact redacted status."""
    transport_fn = (
        live_model_check("urllib_http_transport") if http_transport is None else http_transport
    )
    payload = build_minimal_control_payload(request.effective_model_name)
    resolved_url_secrets: tuple[Any, ...] = ()
    try:
        url, resolved_url_secrets = adapter.resolve_request_url(
            request, secret_resolver=secret_resolver
        )
        headers = adapter.build_request_headers(request, secret_resolver=secret_resolver)
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        timeout = max(1, min(int(request.timeout_seconds), CONTROL_PROBE_TIMEOUT_CAP))
        resp = transport_fn(url, headers, encoded, timeout)
    except _PROBE_ERRORS as exc:
        code = exc.status_code if isinstance(exc, AdapterTransportError) else None
        return {
            "passed": False,
            "status_code": code,
            "detail": scrub_resolved_secrets(
                extract_http_error_detail(str(exc)), resolved_url_secrets
            ),
            "model_id": request.model_id,
        }
    ok = HTTP_OK_MIN <= resp.status_code <= HTTP_OK_MAX
    return {
        "passed": ok,
        "status_code": resp.status_code,
        "detail": ""
        if ok
        else scrub_resolved_secrets(extract_http_error_detail(resp.body), resolved_url_secrets),
        "model_id": request.model_id,
    }


def _resolve_sibling_secret_ref(
    sib: Mapping[str, Any], request: ModelInvocationRequest
) -> str | None:
    """Preserve ``request.secret_ref`` backend when constructing a same-provider sibling probe."""
    req_ref = str(request.secret_ref or "").strip()
    sib_ref = str(sib.get("secret_ref") or "").strip()
    if not req_ref:
        return sib_ref or None
    if not sib_ref:
        return req_ref if sib.get("auth_header") else None
    try:
        req_parsed = parse_secret_ref(req_ref)
        sib_parsed = parse_secret_ref(sib_ref)
    except ValueError:
        return req_ref
    return f"secret://{req_parsed.adapter_id}/{sib_parsed.scope}/{sib_parsed.key_name}"


def _budget_allows(tracker: Any, remaining: int) -> bool:
    if remaining <= 0:
        return False
    return tracker is None or bool(tracker.check_before_call().allowed)


def _skipped_attribution(fault_class: str, safe_detail: str, guidance: str) -> dict[str, Any]:
    return {
        "fault_class": fault_class,
        "failure_id": "model_unavailable",
        "safe_detail": safe_detail,
        "probes_run": 0,
        "control_probe": None,
        "sibling_probe": None,
        "guidance": guidance,
    }


def _synthetic_probe_block_reason(
    slot: Mapping[str, Any], upstream_model: str | None = None
) -> str | None:
    from adapters.quota_engine.compat_bridge import shared_quota_engine  # noqa: PLC0415

    dec = shared_quota_engine().check_admission(slot, upstream_model=upstream_model, is_probe=True)
    return None if dec.admitted else dec.reason


def _maybe_run_sibling_probe(
    ctx: Mapping[str, Any],
) -> dict[str, Any] | None:
    sib = find_healthy_sibling_slot(
        ctx["slot"],
        ctx["models_catalog"],
        usage_snapshot=ctx["usage_snapshot"],
        routing_feedback=ctx["routing_feedback"],
    )
    if sib is None or _synthetic_probe_block_reason(sib) is not None:
        return None
    req = ctx["request"]
    try:
        sib_req = build_model_request_from_catalog(
            sib,
            {"role": "probe", "prompt": "Reply OK."},
            environment=req.environment,
            secret_ref_override=_resolve_sibling_secret_ref(sib, req),
        )
    except ValueError:
        return None
    return _run_minimal_probe(
        ctx["adapter"],
        sib_req,
        secret_resolver=ctx["secret_resolver"],
        http_transport=ctx["http_transport"],
    )


def attribute_http_fault(  # noqa: PLR0913
    *,
    status_code: int,
    raw_error_detail: str,
    slot: Mapping[str, Any],
    request: ModelInvocationRequest,
    adapter: GenericCatalogModelAdapter,
    secret_resolver: SecretResolver,
    http_transport: HttpTransportCallable | None,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    routing_feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    budget_tracker: Any = None,
    probe_budget: int = DEFAULT_PROBE_BUDGET,
    now: float | None = None,
) -> dict[str, Any]:
    """Run bounded control and sibling probes on 400/404/422 to classify root fault cause."""
    safe_detail = extract_http_error_detail(raw_error_detail)
    if status_code in {400, 404, 422} and is_non_chat_endpoint_error(safe_detail):
        msg = (
            f"Model does not support chat completions (HTTP {status_code}); excluded from "
            f"future chat sweeps as SKIPPED_BY_MODALITY. Detail: {safe_detail}"
        )
        return {
            **_skipped_attribution(FAULT_SKIPPED_BY_MODALITY, safe_detail, msg),
            "failure_id": "skipped_by_modality",
        }
    if status_code in {400, 403} and is_access_gate_error(safe_detail):
        msg = (
            f"Provider requires terms acceptance or org access for this model (HTTP {status_code});"
            f" accept provider terms before retrying. Detail: {safe_detail}"
        )
        return {
            **_skipped_attribution(FAULT_UPSTREAM_ACCESS_GATE, safe_detail, msg),
            "failure_id": "access_gated",
        }
    models = _catalog_models_list(models_catalog)
    moment = time.time() if now is None else float(now)
    slot_id = str(slot.get("model_id") or request.model_id).strip()
    if quota_state and slot_id in cooled_slot_ids(quota_state, models or [dict(slot)], moment):
        return _skipped_attribution(
            FAULT_SKIPPED_COOLING,
            safe_detail,
            f"Skipped probes for '{slot_id}' while pool is cooling. Detail: {safe_detail}",
        )
    remaining = max(0, int(probe_budget))
    if not _budget_allows(budget_tracker, remaining):
        msg = f"Skipped probes for '{slot_id}' at budget cap. Detail: {safe_detail}"
        return _skipped_attribution(FAULT_SKIPPED_BUDGET, safe_detail, msg)
    if block_reason := _synthetic_probe_block_reason(slot, request.effective_model_name):
        msg = f"Skipped probe for scarce-RPD '{slot_id}' ({block_reason}). Detail: {safe_detail}"
        return _skipped_attribution(block_reason, safe_detail, msg)
    control = _run_minimal_probe(
        adapter, request, secret_resolver=secret_resolver, http_transport=http_transport
    )
    probes_run, remaining, sibling_result = 1, remaining - 1, None
    if not control.get("passed") and _budget_allows(budget_tracker, remaining):
        sibling_result = _maybe_run_sibling_probe(locals())
        probes_run += int(sibling_result is not None)
    fc, fid, guidance = classify_from_probes(status_code, safe_detail, control, sibling_result)
    return {
        "fault_class": fc,
        "failure_id": fid,
        "safe_detail": safe_detail,
        "probes_run": probes_run,
        "control_probe": control,
        "sibling_probe": sibling_result,
        "guidance": guidance,
    }


__all__ = [
    "ATTRIBUTION_STATUS_CODES",
    "DEFAULT_PROBE_BUDGET",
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
    "attribute_http_fault",
    "build_minimal_control_payload",
    "find_healthy_sibling_slot",
]
