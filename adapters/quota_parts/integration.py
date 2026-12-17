"""Govern one cloud HTTP exchange and release its concurrency permit afterward."""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from adapters.contracts import AdapterTransportError, ModelInvocationRequest
from adapters.quota_parts.buckets import derive_bucket_key, is_loopback_endpoint
from adapters.quota_parts.governor import QuotaGovernor, is_quota_pressure
from adapters.quota_parts.headers import parse_quota_headers

if TYPE_CHECKING:
    from adapters.transport_parts.constants import HttpTransportResponse

_HTTP_OK_MIN = 200
_HTTP_OK_MAX = 299

_LATEST: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "mproven_quota_observation",
    default=None,
)


def latest_quota_observation() -> dict[str, Any] | None:
    """Return the quota observation recorded by the active exchange, when present."""
    return _LATEST.get()


class _ExchangeScope:
    """One in-flight cloud call bound to a governor bucket."""

    def __init__(
        self, governor: QuotaGovernor | None, bucket_key: str, request: ModelInvocationRequest
    ) -> None:
        self._governor = governor
        self._bucket_key = bucket_key
        self._request = request
        self.observation: dict[str, Any] | None = None

    def note_failure(
        self,
        failure_id: str,
        status_code: int | None,
        headers: Mapping[str, str] | None,
    ) -> dict[str, Any] | None:
        """Record pressure when ``failure_id`` or ``status_code`` indicates quota stress."""
        if not is_quota_pressure(status_code, failure_id):
            return self.observation
        return self._record(headers, pressure=True)

    def note_response(self, response: HttpTransportResponse) -> dict[str, Any] | None:
        """Record a completed HTTP response, including non-2xx quota responses."""
        if _HTTP_OK_MIN <= response.status_code <= _HTTP_OK_MAX:
            return self._record(response.headers, pressure=False)
        if is_quota_pressure(response.status_code, "model_unavailable"):
            return self._record(response.headers, pressure=True)
        return self.observation

    def _record(
        self, headers: Mapping[str, str] | None, *, pressure: bool
    ) -> dict[str, Any] | None:
        governor = self._governor
        if governor is None:
            return None
        patterns = governor.policy.header_name_patterns if governor.policy is not None else ()
        observation = parse_quota_headers(headers, patterns)
        observation["pressure"] = pressure
        recorder = governor.record_pressure if pressure else governor.record_success
        self.observation = recorder(
            self._bucket_key,
            observation,
            rpm_limit=self._request.rpm_limit,
            tpm_limit=self._request.tpm_limit,
        )
        return self.observation


@contextmanager
def open_cloud_scope(
    request: ModelInvocationRequest,
    governor: QuotaGovernor | None,
) -> Iterator[_ExchangeScope]:
    """Acquire a cloud permit for ``request`` and release it when the exchange finishes."""
    if governor is None or governor.policy is None or is_loopback_endpoint(request.endpoint_url):
        yield _ExchangeScope(None, "", request)
        return
    bucket_key = derive_bucket_key(
        provider=request.provider,
        endpoint_url=request.endpoint_url,
        secret_ref=request.secret_ref,
        quota_bucket_key=request.quota_bucket_key,
    )
    governor.acquire(bucket_key, rpm_limit=request.rpm_limit, tpm_limit=request.tpm_limit)
    scope = _ExchangeScope(governor, bucket_key, request)
    try:
        yield scope
    finally:
        governor.release(bucket_key)


def execute_governed_http(
    request: ModelInvocationRequest,
    call: Callable[[], HttpTransportResponse],
    *,
    governor: QuotaGovernor | None,
) -> HttpTransportResponse:
    """Run ``call`` inside a quota scope and remember the resulting observation."""
    with open_cloud_scope(request, governor) as scope:
        try:
            response = call()
        except AdapterTransportError as exc:
            observation = scope.note_failure(exc.failure_id, exc.status_code, {})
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
        _LATEST.set(observation)
        return response


def note_exchange_tokens(
    request: ModelInvocationRequest, tokens: int, governor: QuotaGovernor | None
) -> None:
    """Add parsed completion tokens to the catalog-fallback budget for ``request``."""
    if governor is None or governor.policy is None or is_loopback_endpoint(request.endpoint_url):
        return
    if tokens <= 0:
        return
    bucket_key = derive_bucket_key(
        provider=request.provider,
        endpoint_url=request.endpoint_url,
        secret_ref=request.secret_ref,
        quota_bucket_key=request.quota_bucket_key,
    )
    governor.add_tokens(bucket_key, tokens)
