"""Fallback-chain and routing-bound step handlers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .fallback_chain import _build_fallback_metrics, _execute_fallback_chain, _usage_skip_enabled
from .namespace import live_contract
from .requests import _index_models_catalog
from .types import (
    AdapterTransportError,
    ModelAdapter,
    ModelInvocationResponse,
    SecretResolver,
    _optional_clean_str,
)


class _FallbackStepHandler:
    """Stateless-leaning fallback-chain callable with live usage binding and metrics."""

    def __init__(  # noqa: PLR0913
        self,
        ordered_ids: Sequence[str],
        models_by_id: Mapping[str, Mapping[str, Any]],
        adapters: ModelAdapter | Mapping[str, ModelAdapter],
        *,
        secret_resolver: SecretResolver | None,
        output_schema: Mapping[str, Any] | None,
        environment: str,
        upstreams: Mapping[str, str],
        endpoints: Mapping[str, str],
        secret_refs: Mapping[str, str],
        system_instruction: str | None,
        on_response: Callable[[ModelInvocationResponse], None] | None,
        on_attempt: Callable[[dict[str, Any]], None] | None,
        usage_snapshot_provider: Callable[[], Mapping[str, Any] | None] | None,
        usage_update_policy: Mapping[str, Any] | None,
        follow_routing_decision: bool = False,
    ) -> None:
        self._ordered_ids = tuple(ordered_ids)
        self._models_by_id = models_by_id
        self._adapters = adapters
        self._secret_resolver = secret_resolver
        self._output_schema = output_schema
        self._environment = environment
        self._upstreams = dict(upstreams)
        self._endpoints = dict(endpoints)
        self._secret_refs = dict(secret_refs)
        self._system_instruction = system_instruction
        self._on_response = on_response
        self._on_attempt = on_attempt
        self._usage_snapshot_provider = usage_snapshot_provider
        self._usage_update_policy = usage_update_policy
        self._follow_routing_decision = bool(follow_routing_decision)
        self._bound_usage_snapshot: Mapping[str, Any] | None = None
        self._bound_routing_decision: Mapping[str, Any] | None = None
        self.last_invocation_metrics: dict[str, Any] | None = None

    def bind_usage_snapshot(self, usage_snapshot: Mapping[str, Any] | None) -> None:
        """Bind an optional per-attempt ``usage_snapshot`` from a stateless harness caller."""
        self._bound_usage_snapshot = usage_snapshot

    def bind_routing_decision(self, routing_decision: Mapping[str, Any] | None) -> None:
        """Bind an optional per-step catalog ``routing_decision`` for multi-tier execution."""
        if not self._follow_routing_decision:
            return
        self._bound_routing_decision = (
            dict(routing_decision) if isinstance(routing_decision, Mapping) else None
        )

    def _active_ordered_ids(self) -> tuple[str, ...]:
        """Resolve candidate slot order from bound ``routing_decision`` or configured defaults."""
        if not self._follow_routing_decision or not isinstance(
            self._bound_routing_decision, Mapping
        ):
            return self._ordered_ids
        raw_chain = self._bound_routing_decision.get("fallback_chain_candidates")
        seeds: list[str] = []
        if isinstance(raw_chain, list):
            seeds = [
                str(item).strip() for item in raw_chain if isinstance(item, str) and item.strip()
            ]
        if not seeds:
            selected = _optional_clean_str(self._bound_routing_decision.get("selected_model_id"))
            if selected is not None:
                seeds = [selected]
        expanded = live_contract("expand_catalog_fallback_chain")(seeds, self._models_by_id)
        return tuple(expanded) if expanded else self._ordered_ids

    def _active_usage_snapshot(self) -> Mapping[str, Any] | None:
        """Resolve active ``usage_snapshot`` when live usage skipping is enabled by policy."""
        if not _usage_skip_enabled(self._usage_update_policy):
            return None
        if self._bound_usage_snapshot is not None:
            return self._bound_usage_snapshot
        if self._usage_snapshot_provider is not None:
            return self._usage_snapshot_provider()
        return None

    def __call__(self, projected_slice: dict[str, Any]) -> dict[str, Any]:
        self.last_invocation_metrics = None
        ordered_ids = self._active_ordered_ids()
        try:
            delta, metrics = _execute_fallback_chain(
                ordered_ids,
                self._models_by_id,
                projected_slice,
                adapters=self._adapters,
                secret_resolver=self._secret_resolver,
                output_schema=self._output_schema,
                environment=self._environment,
                upstreams=self._upstreams,
                endpoints=self._endpoints,
                secret_refs=self._secret_refs,
                system_instruction=self._system_instruction,
                on_response=self._on_response,
                on_attempt=self._on_attempt,
                usage_snapshot=self._active_usage_snapshot(),
            )
        except AdapterTransportError as exc:
            self.last_invocation_metrics = _build_fallback_metrics(
                model_id=exc.model_id,
                response=None,
                attempted=exc.attempted_models,
                attempt_records=exc.attempt_records,
            )
            raise
        self.last_invocation_metrics = metrics
        return delta


def build_fallback_step_handler(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    candidate_model_ids: Sequence[str],
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    *,
    secret_resolver: SecretResolver | None = None,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_overrides: Mapping[str, str] | None = None,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    secret_ref_overrides: Mapping[str, str] | None = None,
    system_instruction: str | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
    usage_snapshot_provider: Callable[[], Mapping[str, Any] | None] | None = None,
    usage_update_policy: Mapping[str, Any] | None = None,
    follow_routing_decision: bool = False,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Build a ``StepHandler`` walking catalog-declared ``fallback_chain`` slots dynamically."""
    models_by_id = _index_models_catalog(models_catalog)
    ordered_ids = live_contract("expand_catalog_fallback_chain")(candidate_model_ids, models_by_id)
    return _FallbackStepHandler(
        ordered_ids,
        models_by_id,
        adapters,
        secret_resolver=secret_resolver,
        output_schema=output_schema,
        environment=environment,
        upstreams=dict(upstream_model_overrides or {}),
        endpoints=dict(endpoint_url_overrides or {}),
        secret_refs=dict(secret_ref_overrides or {}),
        system_instruction=system_instruction,
        on_response=on_response,
        on_attempt=on_attempt,
        usage_snapshot_provider=usage_snapshot_provider,
        usage_update_policy=usage_update_policy,
        follow_routing_decision=follow_routing_decision,
    )


def build_routed_step_handler(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    adapters: ModelAdapter | Mapping[str, ModelAdapter],
    *,
    default_candidate_model_ids: Sequence[str] = (),
    secret_resolver: SecretResolver | None = None,
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_overrides: Mapping[str, str] | None = None,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    secret_ref_overrides: Mapping[str, str] | None = None,
    system_instruction: str | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
    usage_snapshot_provider: Callable[[], Mapping[str, Any] | None] | None = None,
    usage_update_policy: Mapping[str, Any] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Build a routing-aware ``StepHandler`` consuming per-step catalog routing decisions."""
    models_by_id = _index_models_catalog(models_catalog)
    seeds = list(default_candidate_model_ids) if default_candidate_model_ids else list(models_by_id)
    return live_contract("build_fallback_step_handler")(
        models_by_id,
        seeds,
        adapters,
        secret_resolver=secret_resolver,
        output_schema=output_schema,
        environment=environment,
        upstream_model_overrides=upstream_model_overrides,
        endpoint_url_overrides=endpoint_url_overrides,
        secret_ref_overrides=secret_ref_overrides,
        system_instruction=system_instruction,
        on_response=on_response,
        on_attempt=on_attempt,
        usage_snapshot_provider=usage_snapshot_provider,
        usage_update_policy=usage_update_policy,
        follow_routing_decision=True,
    )
