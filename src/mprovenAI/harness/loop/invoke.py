"""Pluggable step-handler invocation, metrics, and transport classification."""

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any

from mprovenAI.harness.loop.context import (
    StepHandler,
    _StepContext,
)
from mprovenAI.harness.loop.seams import patched_init_handler
from mprovenAI.harness.runtime_policy import (
    lookup_failure_metadata,
    redact_sensitive_text,
)


def _resolve_step_handler(handler: StepHandler | None) -> StepHandler:
    """Return the caller-supplied step handler or fall back to init_handler."""
    return patched_init_handler() if handler is None else handler


def _record_attempted_models(ctx: _StepContext, raw_attempted: Any) -> None:
    """Collect deduplicated attempted model slot IDs from handler metrics or exceptions."""
    if not isinstance(raw_attempted, Sequence) or isinstance(raw_attempted, str | bytes):
        return
    for slot in raw_attempted:
        cleaned = str(slot).strip()
        if cleaned and cleaned not in ctx.attempted_models:
            ctx.attempted_models.append(cleaned)


def _record_failed_attempt_records(ctx: _StepContext, records: Any) -> bool:
    """Collect failed per-slot attempt dicts for policy-controlled usage_snapshot updates."""
    if not isinstance(records, Sequence) or isinstance(records, str | bytes):
        return False
    added = False
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        if str(rec.get("status", "")).strip() != "failed":
            continue
        model_id = str(rec.get("model_id", "")).strip()
        failure_id = str(rec.get("failure_id", "")).strip()
        if model_id and failure_id:
            ctx.pending_failed_attempts.append(
                {
                    "model_id": model_id,
                    "failure_id": failure_id,
                    "retry_after_seconds": rec.get("retry_after_seconds"),
                }
            )
            added = True
    return added


def _record_invocation_metrics(ctx: _StepContext, active_handler: StepHandler) -> bool:
    """Read optional duck-typed ``last_invocation_metrics`` from a completed handler call."""
    metrics = getattr(active_handler, "last_invocation_metrics", None)
    if not isinstance(metrics, Mapping):
        return False
    in_tok = metrics.get("input_tokens")
    out_tok = metrics.get("output_tokens")
    cost = metrics.get("estimated_cost_usd")
    if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok >= 0:
        ctx.input_tokens += in_tok
    if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0:
        ctx.output_tokens += out_tok
    if isinstance(cost, int | float) and not isinstance(cost, bool) and float(cost) >= 0:
        ctx.observed_cost_usd = round(ctx.observed_cost_usd + float(cost), 8)
    raw_model = metrics.get("model_id")
    if isinstance(raw_model, str) and raw_model.strip():
        ctx.observed_model_id = raw_model.strip()
    raw_tier = metrics.get("delegation_tier")
    if isinstance(raw_tier, str) and raw_tier.strip():
        ctx.observed_delegation_tier = raw_tier.strip()
    _record_attempted_models(ctx, metrics.get("attempted_models", ()))
    return _record_failed_attempt_records(ctx, metrics.get("attempt_records", ()))


def _record_exception_failed_attempts(
    ctx: _StepContext,
    exc: Exception,
    failure_id: str,
) -> None:
    """Record failed-slot attempt metadata from a transport exception when handler lacked it."""
    if _record_failed_attempt_records(ctx, getattr(exc, "attempt_records", ())):
        return
    exc_model = str(getattr(exc, "model_id", "") or "").strip()
    if not exc_model and isinstance(ctx.routing_decision, Mapping):
        exc_model = str(ctx.routing_decision.get("selected_model_id") or "").strip()
    if exc_model:
        ctx.pending_failed_attempts.append(
            {
                "model_id": exc_model,
                "failure_id": failure_id,
                "retry_after_seconds": getattr(exc, "retry_after_seconds", None),
            }
        )


def _handle_invoke_exception(
    ctx: _StepContext,
    exc: Exception,
    active_handler: StepHandler,
) -> str:
    """Classify a handler/transport exception using catalog failure metadata without crashing."""
    raw_fid = getattr(exc, "failure_id", None)
    if isinstance(raw_fid, str) and raw_fid.strip():
        failure_id = raw_fid.strip()
    elif isinstance(exc, TimeoutError):
        failure_id = "provider_timeout"
    else:
        failure_id = "model_unavailable"

    meta = lookup_failure_metadata(failure_id, ctx.failures_catalog_path)
    raw_retryable = getattr(exc, "retryable", None)
    retryable = (
        raw_retryable
        if isinstance(raw_retryable, bool)
        else (isinstance(exc, TimeoutError | ConnectionError | OSError) and bool(meta["retryable"]))
    )

    if failure_id not in ctx.failure_ids:
        ctx.failure_ids.append(failure_id)
    if meta["rl_penalty"] is not None:
        ctx.failure_penalties.append(float(meta["rl_penalty"]))
    ctx.last_gate_id = None
    ctx.last_failure_id = failure_id
    ctx.last_retryable = retryable
    ctx.last_failure_policy_id = meta["resilience_policy_id"]
    recorded_from_handler = _record_invocation_metrics(ctx, active_handler)
    _record_attempted_models(ctx, getattr(exc, "attempted_models", ()))
    if not recorded_from_handler:
        _record_exception_failed_attempts(ctx, exc, failure_id)

    raw_guidance = getattr(exc, "plain_english_guidance", None)
    if isinstance(raw_guidance, str) and raw_guidance.strip():
        ctx.user_guidance = redact_sensitive_text(raw_guidance.strip(), redact_pii=True)
    safe_msg = redact_sensitive_text(str(exc), redact_pii=True) or type(exc).__name__
    return f"handler invocation failed ({failure_id}): {safe_msg}"


def _stage_invoke_handler(ctx: _StepContext) -> str | None:
    """Invoke the pluggable step handler with only the projected Ledger slice."""
    if ctx.projected is None:
        return "handler invocation failed: projected payload unavailable"
    active_handler = _resolve_step_handler(ctx.handler)
    binder = getattr(active_handler, "bind_usage_snapshot", None)
    if callable(binder):
        usage_mode = str(ctx.active_usage_update_policy.get("mode", "none"))
        binder(ctx.working_usage_snapshot if usage_mode != "none" else None)
    route_binder = getattr(active_handler, "bind_routing_decision", None)
    if callable(route_binder):
        route_binder(ctx.routing_decision)

    payload_slice = dict(ctx.projected["ledger_slice"])
    if isinstance(ctx.projected.get("retry_context"), Mapping):
        payload_slice["retry_context"] = dict(ctx.projected["retry_context"])
    elif ctx.retry_context is not None:
        payload_slice["retry_context"] = dict(ctx.retry_context)
    try:
        ctx.delta = active_handler(payload_slice)
    except (TimeoutError, ConnectionError) as exc:
        return _handle_invoke_exception(ctx, exc, active_handler)
    except Exception as exc:  # noqa: BLE001
        raw_fid = getattr(exc, "failure_id", None)
        if isinstance(raw_fid, str) and raw_fid.strip():
            return _handle_invoke_exception(ctx, exc, active_handler)
        raise
    _record_invocation_metrics(ctx, active_handler)
    return None
