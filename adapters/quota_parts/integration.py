"""Govern one cloud HTTP exchange and release its concurrency permit afterward."""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from adapters.contracts import AdapterTransportError, ModelInvocationRequest
from adapters.quota_parts.admission_policy import is_single_model_rate_limit
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key, is_loopback_endpoint
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.headers import parse_quota_headers, resolve_effective_quota_cap_scope
from adapters.quota_parts.slot_faults import pressure_scope
from adapters.quota_parts.trickle import resolve_sweep_cooldown_skip_seconds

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
    """One in-flight cloud call bound to a governor bucket and one model slot."""

    def __init__(
        self,
        governor: QuotaGovernor | None,
        bucket_key: str,
        pool_key: str | None,
        request: ModelInvocationRequest,
    ) -> None:
        self._governor = governor
        self._bucket_key = bucket_key
        self._pool_key = pool_key
        self._slot_id = request.model_id
        self._request = request
        self.observation: dict[str, Any] | None = None

    def note_failure(
        self,
        failure_id: str,
        status_code: int | None,
        headers: Mapping[str, str] | None,
        detail: str | None = None,
    ) -> dict[str, Any] | None:
        """Record shared rate limits or a slot-scoped availability fault."""
        scope = pressure_scope(status_code, failure_id, detail=detail)
        if scope is None:
            return self.observation
        if scope == "shared" and is_single_model_rate_limit(detail):
            scope = "slot"
        return self._record(headers, scope=scope, body=detail)

    def note_response(self, response: HttpTransportResponse) -> dict[str, Any] | None:
        """Record a completed HTTP response, including non-2xx quota responses."""
        headers = response.headers or response.quota_headers
        if _HTTP_OK_MIN <= response.status_code <= _HTTP_OK_MAX:
            return self._record(headers, scope="success")
        scope = pressure_scope(response.status_code, "model_unavailable", detail=response.body)
        if scope is None:
            return self.observation
        if scope == "shared" and is_single_model_rate_limit(response.body):
            scope = "slot"
        return self._record(headers, scope=scope, body=response.body)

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
        observation["pressure"] = scope in {"shared", "slot"}
        observation["pressure_scope"] = scope
        if scope == "shared" and (
            cap_scope := resolve_effective_quota_cap_scope(observation, body, now=governor.now())
        ):
            observation["quota_cap_scope"] = cap_scope
        self.observation = self._store(governor, observation, scope)
        return self.observation

    def _store(
        self, governor: QuotaGovernor, observation: dict[str, Any], scope: str
    ) -> dict[str, Any]:
        rpm_limit = self._request.rpm_limit
        tpm_limit = self._request.tpm_limit
        daily_limit = self._request.daily_request_limit
        q_windows = self._request.quota_windows
        if scope == "slot":
            return governor.record_slot_fault(
                self._bucket_key,
                self._slot_id,
                observation,
                rpm_limit=rpm_limit,
                tpm_limit=tpm_limit,
            )
        if scope == "shared":
            return governor.record_pressure(
                self._bucket_key,
                observation,
                rpm_limit=rpm_limit,
                tpm_limit=tpm_limit,
                daily_request_limit=daily_limit,
                quota_windows=q_windows,
                slot_id=self._slot_id,
                pool_key=self._pool_key,
            )
        return governor.record_success(
            self._bucket_key,
            observation,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            daily_request_limit=daily_limit,
            quota_windows=q_windows,
            slot_id=self._slot_id,
            pool_key=self._pool_key,
        )


@contextmanager
def open_cloud_scope(
    request: ModelInvocationRequest,
    governor: QuotaGovernor | None,
) -> Iterator[_ExchangeScope]:
    """Acquire bucket and shared pool permits for ``request`` and release afterward."""
    if governor is None or governor.policy is None or is_loopback_endpoint(request.endpoint_url):
        yield _ExchangeScope(None, "", None, request)
        return
    bucket_key = derive_bucket_key(
        provider=request.provider,
        endpoint_url=request.endpoint_url,
        secret_ref=request.secret_ref,
        quota_bucket_key=request.quota_bucket_key,
    )
    pool_key = derive_pool_key(
        provider=request.provider,
        endpoint_url=request.endpoint_url,
        secret_ref=request.secret_ref,
        quota_pool_key=request.quota_pool_key,
    )
    governor.acquire(
        bucket_key,
        rpm_limit=request.rpm_limit,
        tpm_limit=request.tpm_limit,
        daily_request_limit=request.daily_request_limit,
        quota_windows=request.quota_windows,
        slot_id=request.model_id,
        pool_key=pool_key,
    )
    scope = _ExchangeScope(governor, bucket_key, pool_key, request)
    try:
        yield scope
    finally:
        governor.release(bucket_key, pool_key=pool_key)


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
    raw_ep = endpoint_url_override or slot.get("endpoint_url")
    endpoint_url = str(raw_ep).strip() if isinstance(raw_ep, str) and raw_ep.strip() else None
    if is_loopback_endpoint(endpoint_url):
        return 0.0, "", ""
    raw_secret = secret_ref_override or slot.get("secret_ref")
    secret_ref = (
        str(raw_secret).strip() if isinstance(raw_secret, str) and raw_secret.strip() else None
    )
    provider = str(slot.get("provider") or "").strip()
    raw_bk = slot.get("quota_bucket_key")
    raw_pk = slot.get("quota_pool_key")
    bucket_key = derive_bucket_key(
        provider=provider,
        endpoint_url=endpoint_url,
        secret_ref=secret_ref,
        quota_bucket_key=str(raw_bk).strip()
        if isinstance(raw_bk, str) and raw_bk.strip()
        else None,
    )
    pool_key = derive_pool_key(
        provider=provider,
        endpoint_url=endpoint_url,
        secret_ref=secret_ref,
        quota_pool_key=str(raw_pk).strip() if isinstance(raw_pk, str) and raw_pk.strip() else None,
    )
    slot_id = str(slot.get("model_id") or "").strip()
    base_up = str(slot.get("upstream_model") or "").strip()
    up_ovr = str(upstream_model_override or "").strip()
    fault_sid = f"{slot_id}@{up_ovr}" if slot_id and up_ovr and up_ovr != base_up else slot_id
    return governor.peek_cooldown_detail(
        bucket_key,
        slot_id=fault_sid or None,
        pool_key=pool_key,
    )


def peek_slot_cooldown_seconds(
    slot: Mapping[str, Any],
    *,
    governor: QuotaGovernor | None,
    secret_ref_override: str | None = None,
    endpoint_url_override: str | None = None,
) -> tuple[float, str]:
    """Inspect open bucket, pool, or slot cooldown seconds ahead of an outbound sweep call."""
    remaining, key, _scope = peek_slot_cooldown_detail(
        slot,
        governor=governor,
        secret_ref_override=secret_ref_override,
        endpoint_url_override=endpoint_url_override,
    )
    return remaining, key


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
    pool_key = derive_pool_key(
        provider=request.provider,
        endpoint_url=request.endpoint_url,
        secret_ref=request.secret_ref,
        quota_pool_key=request.quota_pool_key,
    )
    governor.add_tokens(bucket_key, tokens, pool_key=pool_key)
