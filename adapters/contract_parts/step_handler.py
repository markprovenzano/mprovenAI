"""Single-adapter step handler composed from a catalog model slot."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .namespace import live_contract
from .types import (
    AdapterTransportError,
    ModelAdapter,
    ModelInvocationResponse,
    SecretResolver,
    _optional_clean_str,
)


class _AdapterStepHandler:
    """Stateless-leaning callable wrapping one ``ModelAdapter`` with duck-typed metrics."""

    def __init__(  # noqa: PLR0913
        self,
        adapter: ModelAdapter,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None,
        output_schema: Mapping[str, Any] | None,
        environment: str,
        upstream_model_override: str | None,
        endpoint_url_override: str | None,
        secret_ref_override: str | None,
        system_instruction: str | None,
        on_response: Callable[[ModelInvocationResponse], None] | None,
    ) -> None:
        self._adapter = adapter
        self._model_entry = model_entry
        self._secret_resolver = secret_resolver
        self._output_schema = output_schema
        self._environment = environment
        self._upstream_override = upstream_model_override
        self._endpoint_override = endpoint_url_override
        self._secret_ref_override = secret_ref_override
        self._system_instruction = system_instruction
        self._on_response = on_response
        self.last_invocation_metrics: dict[str, Any] | None = None

    def __call__(self, projected_slice: dict[str, Any]) -> dict[str, Any]:
        self.last_invocation_metrics = None
        request = live_contract("build_model_request_from_catalog")(
            self._model_entry,
            projected_slice,
            output_schema=self._output_schema,
            environment=self._environment,
            upstream_model_override=self._upstream_override,
            endpoint_url_override=self._endpoint_override,
            secret_ref_override=self._secret_ref_override,
            system_instruction=self._system_instruction,
        )
        try:
            response = self._adapter.invoke(request, secret_resolver=self._secret_resolver)
        except AdapterTransportError as exc:
            slot_id = exc.model_id or request.model_id
            attempted = list(exc.attempted_models) if exc.attempted_models else [slot_id]
            records = (
                list(exc.attempt_records)
                if exc.attempt_records
                else [
                    {
                        "model_id": slot_id,
                        "status": "failed",
                        "failure_id": exc.failure_id,
                        "retryable": exc.retryable,
                        "retry_after_seconds": exc.retry_after_seconds,
                    }
                ]
            )
            self.last_invocation_metrics = {
                "model_id": slot_id,
                "input_tokens": 0,
                "output_tokens": 0,
                "estimated_cost_usd": 0.0,
                "latency_ms": 0,
                "attempted_models": attempted,
                "attempt_records": records,
            }
            raise
        self.last_invocation_metrics = {
            "model_id": response.model_id,
            "delegation_tier": _optional_clean_str(self._model_entry.get("delegation_tier")),
            "input_tokens": response.input_tokens,
            "output_tokens": response.output_tokens,
            "estimated_cost_usd": response.estimated_cost_usd,
            "latency_ms": response.latency_ms,
            "attempted_models": [response.model_id],
            "attempt_records": [
                {
                    "model_id": response.model_id,
                    "status": "succeeded",
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "estimated_cost_usd": response.estimated_cost_usd,
                    "latency_ms": response.latency_ms,
                }
            ],
        }
        if self._on_response is not None:
            self._on_response(response)
        return dict(response.delta)


def build_step_handler_from_adapter(  # noqa: PLR0913
    adapter: ModelAdapter,
    model_entry: Mapping[str, Any],
    *,
    secret_resolver: SecretResolver | None = None,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_override: str | None = None,
    endpoint_url_override: str | None = None,
    secret_ref_override: str | None = None,
    system_instruction: str | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Wrap a ``ModelAdapter`` into a ``StepHandler`` callable without coupling core to adapters."""
    return _AdapterStepHandler(
        adapter,
        model_entry,
        secret_resolver=secret_resolver,
        output_schema=output_schema,
        environment=environment,
        upstream_model_override=upstream_model_override,
        endpoint_url_override=endpoint_url_override,
        secret_ref_override=secret_ref_override,
        system_instruction=system_instruction,
        on_response=on_response,
    )
