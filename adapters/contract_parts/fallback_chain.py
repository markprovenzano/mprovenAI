"""Sequential catalog fallback attempts, metrics, and exhaustion guidance."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .namespace import live_contract
from .requests import _apply_slot_overrides, _resolve_adapter_for_slot
from .types import (
    AdapterTransportError,
    ModelAdapter,
    ModelInvocationResponse,
    SecretResolver,
    _optional_clean_str,
)


def _classify_fallback_exception(
    exc: Exception,
    model_id: str,
) -> tuple[str, bool, str, int | None]:
    """Return ``(failure_id, retryable, detail, retry_after)`` for a failed fallback attempt."""
    if isinstance(exc, AdapterTransportError):
        return exc.failure_id, exc.retryable, str(exc), exc.retry_after_seconds
    if isinstance(exc, TimeoutError):
        return "provider_timeout", True, f"{model_id}: request timed out", None
    if isinstance(exc, ConnectionError | OSError):
        return "model_unavailable", True, f"{model_id}: endpoint unreachable", None
    if isinstance(exc, PermissionError):
        return "model_unavailable", False, f"{model_id}: {exc}", None
    return "model_unavailable", False, f"{model_id}: {exc}", None


def _slot_blocked_by_usage(
    slot_id: str,
    usage_snapshot: Mapping[str, Any] | None,
) -> str | None:
    """Return skip reason when ``usage_snapshot`` marks ``slot_id`` unready or in cooldown."""
    if not isinstance(usage_snapshot, Mapping):
        return None
    raw_models = usage_snapshot.get("models")
    if not isinstance(raw_models, list):
        return None
    snap_at = usage_snapshot.get("snapshot_at_utc")
    for entry in raw_models:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("model_id", "")).strip() != slot_id:
            continue
        health = str(entry.get("health_status", "healthy")).strip()
        if health in {"unavailable", "rate_limited"}:
            return f"{slot_id}: skipped via usage_snapshot ({health})"
        cooldown = entry.get("cooldown_until_utc")
        if isinstance(cooldown, str) and isinstance(snap_at, str) and cooldown > snap_at:
            return f"{slot_id}: skipped via usage_snapshot cooldown until {cooldown}"
    return None


def _build_exhausted_guidance(
    attempted: Sequence[str],
    failure_id: str,
) -> str:
    """Build clear plain-English next-step guidance when every fallback slot is unavailable."""
    slots_text = ", ".join(attempted) if attempted else "none configured"
    if failure_id == "rate_limit_exceeded":
        return (
            f"All candidate model slots ({slots_text}) reached their rate or quota ceiling. "
            "Wait for quota cooldown, select an available local slot in catalogs/models.json, "
            "or adjust budget bounds in user configuration."
        )
    if failure_id == "provider_timeout":
        return (
            f"All candidate model slots ({slots_text}) timed out before responding. "
            "Confirm the local or routed inference server is responsive, or increase "
            "timeout_seconds on the selected entry in catalogs/models.json."
        )
    return (
        f"No candidate model slot ({slots_text}) could be reached automatically. "
        "Start a local inference runtime (such as Ollama 'ollama serve' or vLLM), or "
        "configure cloud endpoint_url_overrides and secret_ref_overrides pointing to "
        "bitwarden, os_keyring, or local_env from catalogs/secrets.json."
    )


def _try_fallback_slot(  # noqa: PLR0913
    slot_id: str,
    model_entry: Mapping[str, Any],
    projected_slice: dict[str, Any],
    *,
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    secret_resolver: SecretResolver | None,
    output_schema: Mapping[str, Any] | None,
    environment: str,
    upstream_override: str | None,
    endpoint_override: str | None,
    secret_ref_override: str | None,
    system_instruction: str | None,
) -> tuple[ModelInvocationResponse | None, tuple[str, bool, str, int | None] | None]:
    """Attempt one catalog slot returning ``(response, None)`` or ``(None, failure_tuple)``."""
    adapter = _resolve_adapter_for_slot(adapters, str(model_entry.get("adapter_type", "")).strip())
    if adapter is None:
        return None, ("model_unavailable", False, f"{slot_id}: matching adapter unconfigured", None)
    effective_entry = _apply_slot_overrides(
        model_entry,
        endpoint_override=endpoint_override,
        upstream_override=upstream_override,
        secret_ref_override=secret_ref_override,
    )
    readiness = adapter.check_readiness(
        effective_entry,
        secret_resolver=secret_resolver,
        environment=environment,
    )
    if readiness:
        return None, (
            "model_unavailable",
            False,
            f"{slot_id}: readiness {'; '.join(readiness)}",
            None,
        )
    request = live_contract("build_model_request_from_catalog")(
        effective_entry,
        projected_slice,
        output_schema=output_schema,
        environment=environment,
        upstream_model_override=upstream_override,
        endpoint_url_override=endpoint_override,
        secret_ref_override=secret_ref_override,
        system_instruction=system_instruction,
    )
    try:
        response = adapter.invoke(request, secret_resolver=secret_resolver)
    except (
        AdapterTransportError,
        TimeoutError,
        ConnectionError,
        OSError,
        PermissionError,
        KeyError,
        ValueError,
    ) as exc:
        return None, _classify_fallback_exception(exc, slot_id)
    return response, None


def _notify_attempt(
    on_attempt: Callable[[dict[str, Any]], None] | None,
    payload: dict[str, Any],
) -> None:
    """Invoke optional attempt telemetry callback."""
    if on_attempt is not None:
        on_attempt(payload)


def _usage_skip_enabled(usage_update_policy: Mapping[str, Any] | None) -> bool:
    """Return True unless ``usage_update_policy`` explicitly disables live usage skipping."""
    if not isinstance(usage_update_policy, Mapping):
        return True
    return str(usage_update_policy.get("mode", "none")).strip().lower() != "none"


def _build_fallback_metrics(
    *,
    model_id: str,
    response: ModelInvocationResponse | None,
    attempted: Sequence[str],
    attempt_records: Sequence[dict[str, Any]],
    delegation_tier: str | None = None,
) -> dict[str, Any]:
    """Build compact duck-typed invocation metrics for harness telemetry capture."""
    return {
        "model_id": model_id,
        "delegation_tier": delegation_tier,
        "input_tokens": response.input_tokens if response is not None else 0,
        "output_tokens": response.output_tokens if response is not None else 0,
        "estimated_cost_usd": response.estimated_cost_usd if response is not None else 0.0,
        "latency_ms": response.latency_ms if response is not None else 0,
        "attempted_models": list(attempted),
        "attempt_records": [dict(rec) for rec in attempt_records],
    }


def _execute_fallback_chain(  # noqa: PLR0913
    ordered_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
    projected_slice: dict[str, Any],
    *,
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    secret_resolver: SecretResolver | None,
    output_schema: Mapping[str, Any] | None,
    environment: str,
    upstreams: Mapping[str, str],
    endpoints: Mapping[str, str],
    secret_refs: Mapping[str, str],
    system_instruction: str | None,
    on_response: Callable[[ModelInvocationResponse], None] | None,
    on_attempt: Callable[[dict[str, Any]], None] | None,
    usage_snapshot: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Walk ``ordered_ids`` sequentially and raise ``AdapterTransportError`` when all fail."""
    attempted: list[str] = []
    attempt_records: list[dict[str, Any]] = []
    errors: list[str] = []
    primary_failure = "model_unavailable"
    primary_retry_after: int | None = None
    any_retryable = False

    for slot_id in ordered_ids:
        skip_reason = _slot_blocked_by_usage(slot_id, usage_snapshot)
        if skip_reason is not None:
            skip_rec = {"model_id": slot_id, "status": "skipped", "detail": skip_reason}
            attempt_records.append(skip_rec)
            errors.append(skip_reason)
            _notify_attempt(on_attempt, skip_rec)
            continue

        attempted.append(slot_id)
        response, failure = _try_fallback_slot(
            slot_id,
            models_by_id[slot_id],
            projected_slice,
            adapters=adapters,
            secret_resolver=secret_resolver,
            output_schema=output_schema,
            environment=environment,
            upstream_override=upstreams.get(slot_id),
            endpoint_override=endpoints.get(slot_id),
            secret_ref_override=secret_refs.get(slot_id),
            system_instruction=system_instruction,
        )
        if response is not None:
            ok_rec = {
                "model_id": slot_id,
                "status": "succeeded",
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
                "estimated_cost_usd": response.estimated_cost_usd,
                "latency_ms": response.latency_ms,
            }
            attempt_records.append(ok_rec)
            _notify_attempt(on_attempt, ok_rec)
            if on_response is not None:
                on_response(response)
            metrics = _build_fallback_metrics(
                model_id=slot_id,
                response=response,
                attempted=attempted,
                attempt_records=attempt_records,
                delegation_tier=_optional_clean_str(models_by_id[slot_id].get("delegation_tier")),
            )
            return dict(response.delta), metrics

        assert failure is not None
        fid, retryable, detail, retry_after = failure
        if not errors or fid == "rate_limit_exceeded":
            primary_failure = fid
            primary_retry_after = retry_after
        any_retryable = any_retryable or retryable
        errors.append(detail)
        fail_rec = {
            "model_id": slot_id,
            "status": "failed",
            "failure_id": fid,
            "retryable": retryable,
            "retry_after_seconds": retry_after,
            "detail": detail,
        }
        attempt_records.append(fail_rec)
        _notify_attempt(on_attempt, fail_rec)

    guidance = _build_exhausted_guidance(attempted, primary_failure)
    summary = "; ".join(errors) if errors else "zero matching model slots available in catalog"
    last_slot = attempted[-1] if attempted else ""
    raise AdapterTransportError(
        f"all catalog fallback slots unavailable ({summary})",
        failure_id=primary_failure,
        model_id=last_slot,
        retryable=any_retryable,
        attempted_models=attempted,
        plain_english_guidance=guidance,
        retry_after_seconds=primary_retry_after,
        attempt_records=attempt_records,
    )
