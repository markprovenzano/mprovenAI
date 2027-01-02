"""Govern one cloud HTTP exchange and release its concurrency permit afterward."""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from adapters.contract_parts.http_headers import (
    LATEST_QUOTA_OBSERVATION as _LATEST,
)
from adapters.contract_parts.http_headers import latest_quota_observation
from adapters.contracts import AdapterTransportError, ModelInvocationRequest
from adapters.quota_engine.compat_bridge import (
    extract_response_token_usage,
    request_slot_payload,
    sync_exchange_to_engine,
    sync_tokens_to_engine,
)
from adapters.quota_parts.admission_policy import is_single_model_rate_limit
from adapters.quota_parts.buckets import (
    derive_bucket_key,
    is_loopback_endpoint,
    resolve_governor_pool_key,
)
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.headers import (
    is_short_token_rate_limit,
    parse_quota_headers,
    resolve_effective_quota_cap_scope,
)
from adapters.quota_parts.slot_faults import (
    pressure_scope,
    resolve_fault_slot_id,
    slot_cooldown_lookup_keys,
)
from adapters.quota_parts.trickle import resolve_sweep_cooldown_skip_seconds

if TYPE_CHECKING:
    from adapters.transport_parts.constants import HttpTransportResponse

_HTTP_OK_MIN, _HTTP_OK_MAX = 200, 299
_TOKENS_SYNCED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mproven_quota_engine_tokens_synced", default=False
)


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _store_kwargs(request: ModelInvocationRequest, pool_key: str | None) -> dict[str, Any]:
    return {
        "rpm_limit": request.rpm_limit,
        "tpm_limit": request.tpm_limit,
        "daily_request_limit": request.daily_request_limit,
        "quota_windows": request.quota_windows,
        "slot_id": resolve_fault_slot_id(request),
        "pool_key": pool_key,
    }


class _ExchangeScope:
    """One in-flight cloud call bound to a governor bucket, quota engine lease, and model slot."""

    def __init__(  # noqa: PLR0913
        self,
        governor: QuotaGovernor | None,
        bucket_key: str,
        pool_key: str | None,
        request: ModelInvocationRequest,
        *,
        quota_engine: Any = None,
        lease_id: str | None = None,
    ) -> None:
        self._governor, self._bucket_key, self._pool_key = governor, bucket_key, pool_key
        self._slot_id, self._request = request.model_id, request
        self._fault_slot_id = resolve_fault_slot_id(request)
        self._quota_engine, self.lease_id = quota_engine, lease_id
        self.tokens_synced = False
        self.observation: dict[str, Any] | None = None

    def _sync_engine(  # noqa: PLR0913
        self,
        *,
        status_code: int,
        headers: Mapping[str, str] | None,
        error_body: str | None,
        total_tokens: int,
        completion_tokens: int = 0,
        succeeded: bool,
    ) -> None:
        if self._quota_engine is None:
            return
        sync_exchange_to_engine(
            request_slot_payload(self._request),
            upstream_model=self._request.effective_model_name,
            lease_id=self.lease_id,
            status_code=status_code,
            headers=headers,
            error_body=error_body,
            total_tokens=total_tokens,
            completion_tokens=completion_tokens,
            succeeded=succeeded,
            engine=self._quota_engine,
        )
        self.lease_id = None
        self.tokens_synced = total_tokens > 0 or completion_tokens > 0

    def _record_pressure(
        self,
        headers: Mapping[str, str] | None,
        status_code: int | None,
        failure_id: str,
        detail: str | None,
    ) -> dict[str, Any] | None:
        if self._quota_engine is not None and (
            status_code in {402, 429} or failure_id == "rate_limit_exceeded"
        ):
            return self._record(headers, scope="aimd_only", body=detail)
        scope = pressure_scope(status_code, failure_id, detail=detail)
        if scope is None:
            return self.observation
        is_var = self._fault_slot_id != self._slot_id
        no_bkt = not (self._request.quota_bucket_key or "").strip()
        if scope == "shared" and (
            is_single_model_rate_limit(detail) or (self._pool_key is None and (is_var or no_bkt))
        ):
            scope = "slot"
        return self._record(headers, scope=scope, body=detail)

    def note_failure(
        self,
        failure_id: str,
        status_code: int | None,
        headers: Mapping[str, str] | None,
        detail: str | None = None,
    ) -> dict[str, Any] | None:
        """Record shared rate limits or a slot-scoped availability fault."""
        self._sync_engine(
            status_code=int(status_code or 503),
            headers=headers,
            error_body=detail or failure_id,
            total_tokens=0,
            succeeded=False,
        )
        return self._record_pressure(headers, status_code, failure_id, detail)

    def note_response(self, response: HttpTransportResponse) -> dict[str, Any] | None:
        """Record a completed HTTP response, including non-2xx quota responses."""
        headers = response.headers or response.quota_headers
        is_ok = _HTTP_OK_MIN <= response.status_code <= _HTTP_OK_MAX
        tokens, completion = extract_response_token_usage(response.body) if is_ok else (0, 0)
        self._sync_engine(
            status_code=int(response.status_code),
            headers=headers,
            error_body=None if is_ok else response.body,
            total_tokens=tokens,
            completion_tokens=completion,
            succeeded=is_ok,
        )
        if is_ok:
            return self._record(headers, scope="success")
        return self._record_pressure(
            headers, response.status_code, "model_unavailable", response.body
        )

    def _record(
        self,
        headers: Mapping[str, str] | None,
        *,
        scope: str,
        body: str | None = None,
    ) -> dict[str, Any] | None:
        governor = self._governor
        if governor is None:
            return None
        patterns = governor.policy.header_name_patterns if governor.policy is not None else ()
        observation = parse_quota_headers(headers, patterns)
        observation["pressure"] = scope in {"shared", "slot", "aimd_only"}
        observation["pressure_scope"] = scope
        if observation["pressure"] and is_short_token_rate_limit(body):
            observation["short_token_fault"] = True
        if scope == "shared" and (
            cap_scope := resolve_effective_quota_cap_scope(observation, body, now=governor.now())
        ):
            observation["quota_cap_scope"] = cap_scope
        self.observation = self._store(governor, observation, scope)
        return self.observation

    def _store(
        self, governor: QuotaGovernor, observation: dict[str, Any], scope: str
    ) -> dict[str, Any]:
        if scope == "aimd_only":
            return governor.note_aimd_pressure(
                self._bucket_key, observation, **_store_kwargs(self._request, self._pool_key)
            )
        if scope == "slot":
            return governor.record_slot_fault(
                self._bucket_key,
                self._fault_slot_id,
                observation,
                rpm_limit=self._request.rpm_limit,
                tpm_limit=self._request.tpm_limit,
            )
        fn = governor.record_pressure if scope == "shared" else governor.record_success
        return fn(self._bucket_key, observation, **_store_kwargs(self._request, self._pool_key))


def _bucket_and_pool(request: ModelInvocationRequest) -> tuple[str, str | None]:
    prov, ep, sec = request.provider, request.endpoint_url, request.secret_ref
    bk = derive_bucket_key(
        provider=prov, endpoint_url=ep, secret_ref=sec, quota_bucket_key=request.quota_bucket_key
    )
    pk = resolve_governor_pool_key(
        provider=prov, endpoint_url=ep, secret_ref=sec, quota_pool_key=request.quota_pool_key
    )
    return bk, pk


@contextmanager
def open_cloud_scope(
    request: ModelInvocationRequest,
    governor: QuotaGovernor | None,
    *,
    quota_engine: Any = None,
) -> Iterator[_ExchangeScope]:
    """Acquire bucket, pool, and SQLite in-flight lease permits and release afterward."""
    if is_loopback_endpoint(request.endpoint_url):
        yield _ExchangeScope(None, "", None, request)
        return
    lease_id: str | None = None
    if quota_engine is not None:
        lease_id = quota_engine.record_call_start(
            request_slot_payload(request),
            upstream_model=request.effective_model_name,
            job_id=request.model_id,
        )
    active_gov = governor if (governor is not None and governor.policy is not None) else None
    bucket_key, pool_key = _bucket_and_pool(request) if active_gov is not None else ("", None)
    if active_gov is not None:
        active_gov.acquire(bucket_key, **_store_kwargs(request, pool_key))
    scope = _ExchangeScope(
        active_gov, bucket_key, pool_key, request, quota_engine=quota_engine, lease_id=lease_id
    )
    try:
        yield scope
    finally:
        if scope.lease_id and quota_engine is not None:
            quota_engine.store.release_lease(scope.lease_id)
        if active_gov is not None:
            active_gov.release(bucket_key, pool_key=pool_key)


def execute_governed_http(
    request: ModelInvocationRequest,
    call: Callable[[], HttpTransportResponse],
    *,
    governor: QuotaGovernor | None,
    quota_engine: Any = None,
) -> HttpTransportResponse:
    """Run ``call`` inside a quota scope and remember the resulting observation."""
    _TOKENS_SYNCED.set(False)
    with open_cloud_scope(request, governor, quota_engine=quota_engine) as scope:
        try:
            response = call()
        except AdapterTransportError as exc:
            observation = scope.note_failure(
                exc.failure_id, exc.status_code, exc.response_headers, detail=str(exc)
            )
            exc.quota_observation = observation
            _LATEST.set(observation)
            raise
        except TimeoutError:
            _LATEST.set(scope.note_failure("provider_timeout", None, {}))
            raise
        except (ConnectionError, OSError):
            _LATEST.set(scope.note_failure("model_unavailable", None, {}))
            raise
        observation = scope.note_response(response)
        _TOKENS_SYNCED.set(scope.tokens_synced)
        _LATEST.set(observation)
        return response


DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS = resolve_sweep_cooldown_skip_seconds()


def peek_slot_cooldown_detail(  # noqa: PLR0913
    slot: Mapping[str, Any],
    *,
    governor: QuotaGovernor | None,
    secret_ref_override: str | None = None,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
) -> tuple[float, str, str]:
    """Inspect open cooldown returning ``(remaining_seconds, key, scope)``."""
    if governor is None or governor.policy is None:
        return 0.0, "", ""
    keys = slot_cooldown_lookup_keys(
        slot,
        secret_ref_override=secret_ref_override,
        endpoint_url_override=endpoint_url_override,
        upstream_model_override=upstream_model_override,
    )
    if keys is None:
        return 0.0, "", ""
    bk, pk, fault_sid = keys
    return governor.peek_cooldown_detail(bk, slot_id=fault_sid or None, pool_key=pk)


def peek_slot_cooldown_seconds(
    slot: Mapping[str, Any],
    *,
    governor: QuotaGovernor | None,
    secret_ref_override: str | None = None,
    endpoint_url_override: str | None = None,
) -> tuple[float, str]:
    """Inspect open bucket, pool, or slot cooldown seconds ahead of an outbound sweep call."""
    return peek_slot_cooldown_detail(
        slot,
        governor=governor,
        secret_ref_override=secret_ref_override,
        endpoint_url_override=endpoint_url_override,
    )[:2]


def note_exchange_tokens(
    request: ModelInvocationRequest,
    tokens: int,
    governor: QuotaGovernor | None,
    *,
    completion_tokens: int = 0,
    quota_engine: Any = None,
) -> None:
    """Add parsed completion tokens to the governor and quota engine without double-counting."""
    if is_loopback_endpoint(request.endpoint_url) or (tokens <= 0 and completion_tokens <= 0):
        return
    if quota_engine is not None and not _TOKENS_SYNCED.get():
        sync_tokens_to_engine(
            request_slot_payload(request),
            tokens,
            completion_tokens=completion_tokens,
            upstream_model=request.effective_model_name,
            engine=quota_engine,
        )
    if governor is not None and governor.policy is not None and tokens > 0:
        bucket_key, pool_key = _bucket_and_pool(request)
        governor.add_tokens(bucket_key, tokens, pool_key=pool_key)


__all__ = [
    "DEFAULT_SWEEP_COOLDOWN_SKIP_SECONDS",
    "execute_governed_http",
    "latest_quota_observation",
    "note_exchange_tokens",
    "open_cloud_scope",
    "peek_slot_cooldown_detail",
    "peek_slot_cooldown_seconds",
]
