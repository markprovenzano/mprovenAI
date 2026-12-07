"""Generic catalog-driven HTTP transport adapter implementing ``adapters.ModelAdapter``.

Lives strictly outside ``src/mprovenAI/`` to preserve the layered Adapter boundary.
Accepts all model identifiers, endpoints, API paths, auth headers, sampling bounds,
and pricing rates purely from ``catalogs/models.json`` and ``ModelInvocationRequest``
with zero hardcoded model names or routing choices.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from adapters.contracts import (
    REDACTED_SECRET_PLACEHOLDER,
    AdapterTransportError,
    ModelInvocationRequest,
    ModelInvocationResponse,
    SecretResolver,
    parse_secret_ref,
    validate_secret_ref_setup,
)

ALLOWED_HTTP_SCHEMES: frozenset[str] = frozenset({"http", "https"})
OPENAI_COMPATIBLE_ADAPTER_TYPES: frozenset[str] = frozenset(
    {"openai_compatible", "ollama", "litellm", "vllm"}
)
DEFAULT_API_PATH = "/chat/completions"
DEFAULT_AUTH_HEADER = "Authorization"
DEFAULT_AUTH_SCHEME = "Bearer"
DEFAULT_SYSTEM_INSTRUCTION = (
    "Return one JSON object conforming to the step_decision schema with affirmative wording."
)
HTTP_OK_MIN = 200
HTTP_OK_MAX = 299
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_TIMEOUT = 408
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVER_ERROR_MIN = 500
HTTP_GATEWAY_TIMEOUT = 504
TOKENS_PER_MILLION = 1_000_000.0
MAX_RAW_TEXT_CHARS = 500

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)
_SECRET_LIKE_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._-]{12,}"
    r"|sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{12,}"
    r"|sk-ant-(?:api\d{2}|admin\d{2})-[A-Za-z0-9_-]{12,}"
    r"|sk-[A-Za-z0-9]{20,}"
    r"|xai-[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|hf_[A-Za-z0-9]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|AKIA[0-9A-Z]{16})"
)


@dataclass(frozen=True)
class HttpTransportResponse:
    """Normalized HTTP response returned by an injectable transport callable."""

    status_code: int
    body: str
    headers: Mapping[str, str]
    latency_ms: int = 0


HttpTransportCallable = Callable[
    [str, Mapping[str, str], bytes, int],
    HttpTransportResponse,
]
HttpProbeCallable = Callable[
    [str, Mapping[str, str], int],
    HttpTransportResponse,
]
DEFAULT_HEALTH_PATH = "/models"
DEFAULT_PROBE_TIMEOUT_SECONDS = 5


def is_valid_http_endpoint(url: Any) -> bool:
    """Return True when ``url`` is a well-formed ``http://`` or ``https://`` URL."""
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urllib_parse.urlsplit(url.strip())
    return parsed.scheme.lower() in ALLOWED_HTTP_SCHEMES and bool(parsed.netloc)


def _redact_raw_excerpt(text: str) -> str:
    """Redact secret-like tokens and bound length for safe diagnostic storage."""
    redacted = _SECRET_LIKE_RE.sub(REDACTED_SECRET_PLACEHOLDER, text)
    if len(redacted) <= MAX_RAW_TEXT_CHARS:
        return redacted
    return f"{redacted[:MAX_RAW_TEXT_CHARS]}..."


def _strip_json_fence(content: str) -> str:
    """Remove optional surrounding markdown JSON code fences from model text."""
    stripped = content.strip()
    match = _CODE_FENCE_RE.match(stripped)
    return match.group(1).strip() if match is not None else stripped


def _non_negative_int(value: Any) -> int:
    """Return a non-negative integer excluding booleans, defaulting to zero."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _extract_content_and_usage(envelope: Mapping[str, Any]) -> tuple[Any, int, int]:
    """Extract completion content and token counts from OpenAI-compatible or native JSON."""
    usage = envelope.get("usage")
    in_tokens = 0
    out_tokens = 0
    if isinstance(usage, Mapping):
        in_tokens = _non_negative_int(usage.get("prompt_tokens"))
        out_tokens = _non_negative_int(usage.get("completion_tokens"))
    else:
        in_tokens = _non_negative_int(envelope.get("prompt_eval_count"))
        out_tokens = _non_negative_int(envelope.get("eval_count"))

    choices = envelope.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], Mapping):
        message = choices[0].get("message")
        if isinstance(message, Mapping) and "content" in message:
            return message["content"], in_tokens, out_tokens
        if "text" in choices[0]:
            return choices[0]["text"], in_tokens, out_tokens

    message = envelope.get("message")
    if isinstance(message, Mapping) and "content" in message:
        return message["content"], in_tokens, out_tokens

    return envelope, in_tokens, out_tokens


def _parse_delta_payload(content: Any) -> dict[str, Any]:
    """Parse completion content (mapping or JSON string) into a step-decision dict."""
    if isinstance(content, Mapping):
        return dict(content)
    if not isinstance(content, str) or not content.strip():
        raise ValueError("model response content is empty or unsupported")
    cleaned = _strip_json_fence(content)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"model response content is invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("model response JSON must decode to an object")
    return parsed


def _estimate_response_cost(
    request: ModelInvocationRequest,
    input_tokens: int,
    output_tokens: int,
) -> float:
    """Compute estimated USD cost from catalog pricing rates on ``request``."""
    cost = (
        input_tokens * max(0.0, request.cost_per_1m_input)
        + output_tokens * max(0.0, request.cost_per_1m_output)
    ) / TOKENS_PER_MILLION
    return round(cost, 8)


def _parse_retry_after_seconds(headers: Mapping[str, str] | None) -> int | None:
    """Extract an optional non-negative integer ``Retry-After`` header duration in seconds."""
    if not isinstance(headers, Mapping):
        return None
    for key, value in headers.items():
        if str(key).strip().lower() == "retry-after":
            cleaned = str(value).strip()
            if cleaned.isdigit():
                return int(cleaned)
    return None


def classify_http_status_error(
    status_code: int,
    *,
    model_id: str,
    safe_detail: str,
    retry_after_seconds: int | None = None,
) -> AdapterTransportError:
    """Map a non-2xx HTTP status into a structured, redacted ``AdapterTransportError``."""
    if status_code == HTTP_TOO_MANY_REQUESTS:
        return AdapterTransportError(
            f"model transport returned HTTP {status_code}: {safe_detail}",
            failure_id="rate_limit_exceeded",
            model_id=model_id,
            retryable=True,
            status_code=status_code,
            attempted_models=(model_id,) if model_id else (),
            plain_english_guidance=(
                f"Model slot '{model_id}' hit a rate or quota limit (HTTP 429). "
                "Allow catalog fallback to an alternate slot, wait for quota cooldown, "
                "or switch to a local model slot in catalogs/models.json."
            ),
            retry_after_seconds=retry_after_seconds,
        )
    if status_code in {HTTP_TIMEOUT, HTTP_GATEWAY_TIMEOUT}:
        return AdapterTransportError(
            f"model transport returned HTTP {status_code}: {safe_detail}",
            failure_id="provider_timeout",
            model_id=model_id,
            retryable=True,
            status_code=status_code,
            attempted_models=(model_id,) if model_id else (),
            plain_english_guidance=(
                f"Model slot '{model_id}' timed out (HTTP {status_code}). "
                "Verify the inference endpoint is responsive, try a fallback slot, or "
                "increase timeout_seconds in catalogs/models.json."
            ),
            retry_after_seconds=retry_after_seconds,
        )
    if status_code in {HTTP_UNAUTHORIZED, HTTP_FORBIDDEN}:
        return AdapterTransportError(
            f"model transport returned HTTP {status_code}: {safe_detail}",
            failure_id="model_unavailable",
            model_id=model_id,
            retryable=False,
            status_code=status_code,
            attempted_models=(model_id,) if model_id else (),
            plain_english_guidance=(
                f"Authentication failed for model slot '{model_id}' (HTTP {status_code}). "
                "Verify the selected secret:// reference and backend in catalogs/secrets.json, "
                "or switch to a local slot requiring zero external credentials."
            ),
        )
    is_server_err = status_code >= HTTP_SERVER_ERROR_MIN
    return AdapterTransportError(
        f"model transport returned HTTP {status_code}: {safe_detail}",
        failure_id="model_unavailable",
        model_id=model_id,
        retryable=is_server_err,
        status_code=status_code,
        attempted_models=(model_id,) if model_id else (),
        plain_english_guidance=(
            f"Model slot '{model_id}' returned HTTP {status_code} and could not complete "
            "the request. Confirm endpoint_url and upstream_model in catalogs/models.json "
            "or route through an available fallback slot."
        ),
        retry_after_seconds=retry_after_seconds if is_server_err else None,
    )


def urllib_http_get_probe(
    url: str,
    headers: Mapping[str, str],
    timeout_seconds: int = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> HttpTransportResponse:
    """Execute a lightweight synchronous HTTP GET reachability probe using stdlib urllib."""
    if not is_valid_http_endpoint(url):
        raise ValueError(f"unsupported or invalid HTTP probe URL: {url!r}")
    req = urllib_request.Request(url, headers=dict(headers), method="GET")
    started = time.monotonic()
    try:
        with urllib_request.urlopen(req, timeout=timeout_seconds) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
            status = int(getattr(resp, "status", HTTP_OK_MIN))
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
    except urllib_error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
        err_headers = (
            {str(k): str(v) for k, v in exc.headers.items()} if exc.headers is not None else {}
        )
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        return HttpTransportResponse(
            status_code=int(exc.code),
            body=err_body,
            headers=err_headers,
            latency_ms=elapsed,
        )
    except TimeoutError as exc:
        raise AdapterTransportError(
            f"endpoint reachability probe timed out after {timeout_seconds}s: {url}",
            failure_id="provider_timeout",
            retryable=True,
        ) from exc
    except urllib_error.URLError as exc:
        safe_reason = _redact_raw_excerpt(str(getattr(exc, "reason", exc)))
        raise AdapterTransportError(
            f"endpoint reachability probe unreachable ({safe_reason}): {url}",
            failure_id="model_unavailable",
            retryable=True,
        ) from exc
    elapsed = max(0, int((time.monotonic() - started) * 1000))
    return HttpTransportResponse(
        status_code=status,
        body=raw_body,
        headers=resp_headers,
        latency_ms=elapsed,
    )


def _extract_discovered_model_ids(raw_body: str) -> list[str]:
    """Extract discovered model IDs from OpenAI ``/models`` or Ollama ``/tags`` responses."""
    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, Mapping):
        return []
    items = parsed.get("data") if isinstance(parsed.get("data"), list) else parsed.get("models")
    if not isinstance(items, list):
        return []
    discovered: list[str] = []
    for entry in items:
        if not isinstance(entry, Mapping):
            continue
        ident = entry.get("id") or entry.get("name") or entry.get("model")
        if isinstance(ident, str) and ident.strip():
            discovered.append(ident.strip())
    return discovered


def _build_probe_url(endpoint_url: str, health_path: str) -> str:
    """Build a normalized reachability probe URL from ``endpoint_url`` and ``health_path``."""
    base = endpoint_url.strip().rstrip("/")
    clean_path = health_path.strip()
    if not clean_path:
        return base
    normalized = clean_path if clean_path.startswith("/") else f"/{clean_path}"
    if base.endswith(normalized):
        return base
    return f"{base}{normalized}"


def urllib_http_transport(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout_seconds: int,
) -> HttpTransportResponse:
    """Execute a synchronous JSON HTTP POST request using the Python standard library."""
    if not is_valid_http_endpoint(url):
        raise ValueError(f"unsupported or invalid HTTP endpoint URL: {url!r}")
    req = urllib_request.Request(
        url,
        data=body,
        headers=dict(headers),
        method="POST",
    )
    started = time.monotonic()
    try:
        with urllib_request.urlopen(req, timeout=timeout_seconds) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
            status = int(getattr(resp, "status", HTTP_OK_MIN))
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
    except urllib_error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
        err_headers = (
            {str(k): str(v) for k, v in exc.headers.items()} if exc.headers is not None else {}
        )
        elapsed = max(0, int((time.monotonic() - started) * 1000))
        return HttpTransportResponse(
            status_code=int(exc.code),
            body=err_body,
            headers=err_headers,
            latency_ms=elapsed,
        )
    except TimeoutError as exc:
        raise AdapterTransportError(
            f"model endpoint timed out after {timeout_seconds}s: {url}",
            failure_id="provider_timeout",
            retryable=True,
            plain_english_guidance=(
                "The selected inference endpoint timed out. Confirm the service is running "
                "or select an alternate slot in catalogs/models.json."
            ),
        ) from exc
    except urllib_error.URLError as exc:
        is_timeout = isinstance(getattr(exc, "reason", None), TimeoutError)
        safe_reason = _redact_raw_excerpt(str(getattr(exc, "reason", exc)))
        raise AdapterTransportError(
            f"model endpoint unreachable ({safe_reason}): {url}",
            failure_id="provider_timeout" if is_timeout else "model_unavailable",
            retryable=True,
            plain_english_guidance=(
                "The configured inference endpoint appears offline or unreachable. "
                "Start the local model runtime or select another reachable slot in "
                "catalogs/models.json."
            ),
        ) from exc
    elapsed = max(0, int((time.monotonic() - started) * 1000))
    return HttpTransportResponse(
        status_code=status,
        body=raw_body,
        headers=resp_headers,
        latency_ms=elapsed,
    )


class GenericCatalogModelAdapter:
    """Catalog-driven HTTP ``ModelAdapter`` with zero hardcoded model or routing choices.

    Consumes endpoint URLs, model names, API paths, auth header contracts, sampling
    settings, and pricing directly from ``catalogs/models.json`` entries via
    ``ModelInvocationRequest``. Credentials referenced via ``secret://`` resolve strictly
    at the outbound header-construction edge via ``SecretResolver``.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        adapter_type: str = "openai_compatible",
        supported_adapter_types: Collection[str] | None = None,
        default_api_path: str = DEFAULT_API_PATH,
        default_auth_header: str = DEFAULT_AUTH_HEADER,
        default_auth_scheme: str = DEFAULT_AUTH_SCHEME,
        default_system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION,
        http_transport: HttpTransportCallable | None = None,
        http_probe: HttpProbeCallable | None = None,
    ) -> None:
        cleaned_type = adapter_type.strip()
        if not cleaned_type:
            raise ValueError("adapter_type must be a non-blank string")
        self._adapter_type = cleaned_type
        if supported_adapter_types is None:
            self._supported_adapter_types = frozenset({cleaned_type})
        else:
            normalized = {
                str(item).strip() for item in supported_adapter_types if str(item).strip()
            }
            normalized.add(cleaned_type)
            self._supported_adapter_types = frozenset(normalized)
        self._default_api_path = default_api_path.strip()
        self._default_auth_header = default_auth_header.strip() or DEFAULT_AUTH_HEADER
        self._default_auth_scheme = default_auth_scheme.strip()
        self._default_system_instruction = (
            default_system_instruction.strip() or DEFAULT_SYSTEM_INSTRUCTION
        )
        self._http_transport: HttpTransportCallable = (
            urllib_http_transport if http_transport is None else http_transport
        )
        default_probe: HttpProbeCallable = urllib_http_get_probe
        self._http_probe: HttpProbeCallable = default_probe if http_probe is None else http_probe

    @classmethod
    def for_openai_compatible_family(
        cls,
        *,
        http_transport: HttpTransportCallable | None = None,
        http_probe: HttpProbeCallable | None = None,
        default_system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION,
    ) -> GenericCatalogModelAdapter:
        """Create a generic adapter accepting OpenAI-compatible, Ollama, LiteLLM, and vLLM slots."""
        return cls(
            adapter_type="openai_compatible",
            supported_adapter_types=OPENAI_COMPATIBLE_ADAPTER_TYPES,
            default_system_instruction=default_system_instruction,
            http_transport=http_transport,
            http_probe=http_probe,
        )

    @classmethod
    def for_catalog_models(
        cls,
        models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
        *,
        http_transport: HttpTransportCallable | None = None,
        http_probe: HttpProbeCallable | None = None,
        default_system_instruction: str = DEFAULT_SYSTEM_INSTRUCTION,
    ) -> GenericCatalogModelAdapter:
        """Build a catalog-driven adapter supporting all HTTP adapter types declared in models."""
        raw_models = (
            models_catalog.get("models", [])
            if isinstance(models_catalog, Mapping)
            else list(models_catalog)
        )
        discovered = {
            str(entry.get("adapter_type", "")).strip()
            for entry in raw_models
            if isinstance(entry, Mapping)
            and str(entry.get("adapter_type", "")).strip() in OPENAI_COMPATIBLE_ADAPTER_TYPES
        }
        supported = discovered or set(OPENAI_COMPATIBLE_ADAPTER_TYPES)
        return cls(
            adapter_type="openai_compatible",
            supported_adapter_types=supported,
            default_system_instruction=default_system_instruction,
            http_transport=http_transport,
            http_probe=http_probe,
        )

    def _build_probe_headers(
        self,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None,
        environment: str,
    ) -> dict[str, str]:
        """Build redacted-edge GET probe headers resolving ``secret://`` only when configured."""
        headers: dict[str, str] = {"Accept": "application/json"}
        raw_ref = model_entry.get("secret_ref")
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            return headers
        if secret_resolver is None:
            raise PermissionError(f"secret_resolver required for secret_ref {raw_ref.strip()}")
        secret_val = secret_resolver.resolve(raw_ref.strip(), environment=environment)
        header_name = str(model_entry.get("auth_header") or self._default_auth_header).strip()
        raw_scheme = model_entry.get("auth_scheme")
        scheme = (
            str(raw_scheme).strip() if isinstance(raw_scheme, str) else self._default_auth_scheme
        )
        raw_token = secret_val.reveal()
        headers[header_name] = f"{scheme} {raw_token}" if scheme else raw_token
        return headers

    def probe_endpoint_reachability(  # noqa: PLR0913
        self,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
        environment: str = "local",
        endpoint_url_override: str | None = None,
        health_path: str = DEFAULT_HEALTH_PATH,
        timeout_seconds: int = DEFAULT_PROBE_TIMEOUT_SECONDS,
        probe_transport: HttpProbeCallable | None = None,
    ) -> dict[str, Any]:
        """Execute an opt-in redacted HTTP GET reachability probe for a local or cloud slot."""
        model_id = str(model_entry.get("model_id", "")).strip() or "<missing_model_id>"
        endpoint = (
            endpoint_url_override.strip()
            if isinstance(endpoint_url_override, str) and endpoint_url_override.strip()
            else str(model_entry.get("endpoint_url") or "").strip()
        )
        if not is_valid_http_endpoint(endpoint):
            return {
                "model_id": model_id,
                "reachable": False,
                "url": None,
                "status_code": None,
                "latency_ms": 0,
                "discovered_models": [],
                "error": (
                    "valid http:// or https:// endpoint_url is required for reachability probe"
                ),
                "guidance": (
                    f"Supply an http(s) endpoint_url for model slot {model_id!r} via user "
                    "configuration or catalogs/models.json ahead of live probing."
                ),
            }
        probe_url = _build_probe_url(endpoint, health_path)
        try:
            headers = self._build_probe_headers(
                model_entry,
                secret_resolver=secret_resolver,
                environment=environment,
            )
            probe_fn = self._http_probe if probe_transport is None else probe_transport
            resp = probe_fn(probe_url, headers, max(1, int(timeout_seconds)))
        except (AdapterTransportError, KeyError, PermissionError, ValueError, OSError) as exc:
            safe_err = _redact_raw_excerpt(str(exc))
            return {
                "model_id": model_id,
                "reachable": False,
                "url": probe_url,
                "status_code": None,
                "latency_ms": 0,
                "discovered_models": [],
                "error": safe_err,
                "guidance": (
                    f"Model slot {model_id!r} endpoint is offline or unreachable at {probe_url}. "
                    "Start the local inference server or verify endpoint_url and secret:// setup."
                ),
            }
        reachable = HTTP_OK_MIN <= resp.status_code <= HTTP_OK_MAX
        discovered = _extract_discovered_model_ids(resp.body) if reachable else []
        err_msg = (
            None if reachable else f"HTTP {resp.status_code}: {_redact_raw_excerpt(resp.body)}"
        )
        return {
            "model_id": model_id,
            "reachable": reachable,
            "url": probe_url,
            "status_code": resp.status_code,
            "latency_ms": resp.latency_ms,
            "discovered_models": discovered,
            "error": err_msg,
            "guidance": (
                f"Model slot {model_id!r} responded cleanly at {probe_url}."
                if reachable
                else f"Model slot {model_id!r} returned HTTP {resp.status_code} at {probe_url}; "
                "verify endpoint path and external secret configuration."
            ),
        }

    def check_slot_onboarding_readiness(  # noqa: PLR0913
        self,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
        secrets_catalog: Mapping[str, Any] | None = None,
        environment: str = "local",
        probe_secret: bool = False,
        endpoint_url_override: str | None = None,
        upstream_model_override: str | None = None,
        probe_endpoint: bool = False,
        health_path: str = DEFAULT_HEALTH_PATH,
        probe_transport: HttpProbeCallable | None = None,
    ) -> dict[str, Any]:
        """Return structured redacted onboarding diagnostics and setup guidance for one slot."""
        effective_entry = dict(model_entry)
        if isinstance(endpoint_url_override, str) and endpoint_url_override.strip():
            effective_entry["endpoint_url"] = endpoint_url_override.strip()
        if isinstance(upstream_model_override, str) and upstream_model_override.strip():
            effective_entry["upstream_model"] = upstream_model_override.strip()

        model_id = str(effective_entry.get("model_id", "")).strip() or "<missing_model_id>"
        transport_issues = self.check_readiness(
            effective_entry,
            secret_resolver=secret_resolver,
            environment=environment,
        )
        raw_secret_ref = effective_entry.get("secret_ref")
        secret_ref = str(raw_secret_ref).strip() if isinstance(raw_secret_ref, str) else None
        secret_result = validate_secret_ref_setup(
            secret_ref,
            secrets_catalog=secrets_catalog,
            secret_resolver=secret_resolver,
            environment=environment,
            probe_resolve=probe_secret,
        )
        combined_issues = list(transport_issues)
        for err in secret_result.errors:
            if err not in combined_issues:
                combined_issues.append(err)
        endpoint_probe: dict[str, Any] | None = None
        if probe_endpoint and not combined_issues:
            endpoint_probe = self.probe_endpoint_reachability(
                effective_entry,
                secret_resolver=secret_resolver,
                environment=environment,
                health_path=health_path,
                probe_transport=probe_transport,
            )
            if not endpoint_probe["reachable"] and endpoint_probe["error"]:
                combined_issues.append(f"endpoint probe failed: {endpoint_probe['error']}")
        guidance = (
            f"Model slot {model_id!r} passed transport and secret onboarding checks."
            if not combined_issues
            else (
                f"Complete onboarding prerequisites for model slot {model_id!r}: "
                f"{'; '.join(combined_issues)}."
            )
        )
        return {
            "model_id": model_id,
            "ready": not combined_issues,
            "transport_issues": transport_issues,
            "secret_ready": secret_result.ready,
            "secret_resolved": secret_result.resolved,
            "endpoint_probe": endpoint_probe,
            "setup_steps": list(secret_result.setup_steps),
            "issues": combined_issues,
            "guidance": guidance,
        }

    @property
    def adapter_type(self) -> str:
        """Primary cataloged adapter protocol identifier."""
        return self._adapter_type

    @property
    def supported_adapter_types(self) -> frozenset[str]:
        """Cataloged ``adapter_type`` identifiers accepted by this transport adapter."""
        return self._supported_adapter_types

    def _check_secret_readiness(
        self,
        secret_ref: Any,
        secret_resolver: SecretResolver | None,
        environment: str,
    ) -> list[str]:
        """Verify ``secret_ref`` format, resolver alignment, and environment permission."""
        if secret_ref is None:
            return []
        try:
            parsed = parse_secret_ref(str(secret_ref))
        except ValueError as exc:
            return [str(exc)]
        issue: str | None = None
        if secret_resolver is None:
            issue = f"secret_resolver required for secret_ref {parsed.raw_ref}"
        else:
            check_fn = getattr(secret_resolver, "check_secret_ref", None)
            if callable(check_fn):
                raw_issue = check_fn(parsed.raw_ref, environment=environment)
                issue = str(raw_issue) if raw_issue else None
            elif secret_resolver.adapter_id != parsed.adapter_id:
                issue = (
                    f"secret_resolver adapter_id {secret_resolver.adapter_id!r} "
                    f"differs from secret_ref adapter {parsed.adapter_id!r}"
                )
            elif not secret_resolver.supports_environment(environment):
                issue = f"secret_resolver excludes environment {environment!r}"
        return [issue] if issue else []

    def check_readiness(
        self,
        model_entry: Mapping[str, Any],
        *,
        secret_resolver: SecretResolver | None = None,
        environment: str = "local",
    ) -> list[str]:
        """Verify catalog slot transport readiness returning empty list when ready."""
        issues: list[str] = []
        slot_adapter = str(model_entry.get("adapter_type", "")).strip()
        if slot_adapter not in self._supported_adapter_types:
            issues.append(
                f"adapter_type {slot_adapter!r} outside supported "
                f"{sorted(self._supported_adapter_types)}"
            )
        endpoint_url = model_entry.get("endpoint_url")
        if not is_valid_http_endpoint(endpoint_url):
            issues.append("valid http:// or https:// endpoint_url is required")
        issues.extend(
            self._check_secret_readiness(
                model_entry.get("secret_ref"),
                secret_resolver,
                environment,
            )
        )
        return issues

    def build_request_url(self, request: ModelInvocationRequest) -> str:
        """Construct the validated outbound HTTP URL from catalog ``endpoint_url`` and path."""
        if not is_valid_http_endpoint(request.endpoint_url):
            raise ValueError(
                f"model slot {request.model_id!r} requires a valid http(s) endpoint_url"
            )
        base = str(request.endpoint_url).strip().rstrip("/")
        api_path = (
            request.api_path.strip()
            if isinstance(request.api_path, str) and request.api_path.strip()
            else self._default_api_path
        )
        if not api_path:
            return base
        normalized_path = api_path if api_path.startswith("/") else f"/{api_path}"
        if base.endswith(normalized_path):
            return base
        return f"{base}{normalized_path}"

    def build_request_headers(
        self,
        request: ModelInvocationRequest,
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> dict[str, str]:
        """Build outbound HTTP headers resolving ``secret://`` strictly at the transport edge."""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if isinstance(request.extra_headers, Mapping):
            for key, value in request.extra_headers.items():
                headers[str(key)] = str(value)

        if request.secret_ref is not None:
            readiness_errors = self._check_secret_readiness(
                request.secret_ref,
                secret_resolver,
                request.environment,
            )
            if readiness_errors or secret_resolver is None:
                raise PermissionError("; ".join(readiness_errors or ["missing secret_resolver"]))
            secret_value = secret_resolver.resolve(
                request.secret_ref,
                environment=request.environment,
            )
            header_name = request.auth_header or self._default_auth_header
            scheme = (
                request.auth_scheme
                if request.auth_scheme is not None
                else self._default_auth_scheme
            )
            raw_token = secret_value.reveal()
            headers[header_name] = f"{scheme} {raw_token}" if scheme else raw_token
        return headers

    def build_request_payload(self, request: ModelInvocationRequest) -> dict[str, Any]:
        """Construct a provider-agnostic JSON completion body purely from ``request``."""
        system_text = request.system_instruction or self._default_system_instruction
        payload: dict[str, Any] = {
            "model": request.effective_model_name,
            "messages": [
                {"role": "system", "content": system_text},
                {"role": "user", "content": request.projected_prompt},
            ],
            "temperature": request.temperature,
            "top_p": request.top_p,
            "max_tokens": request.max_output_tokens,
        }
        if request.stop_sequences:
            payload["stop"] = list(request.stop_sequences)
        if isinstance(request.output_schema, Mapping):
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "step_decision",
                    "strict": True,
                    "schema": dict(request.output_schema),
                },
            }
        else:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def parse_response_body(self, raw_body: str) -> tuple[dict[str, Any], int, int, str]:
        """Decode an HTTP response body into ``(delta, input_tokens, output_tokens, excerpt)``."""
        try:
            envelope = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise ValueError(f"transport response body is invalid JSON: {exc}") from exc
        if not isinstance(envelope, Mapping):
            raise ValueError("transport response JSON must be an object")
        content, in_tokens, out_tokens = _extract_content_and_usage(envelope)
        delta = _parse_delta_payload(content)
        excerpt = _redact_raw_excerpt(str(content))
        return delta, in_tokens, out_tokens, excerpt

    def invoke(
        self,
        request: ModelInvocationRequest,
        *,
        secret_resolver: SecretResolver | None = None,
    ) -> ModelInvocationResponse:
        """Execute one stateless catalog-driven HTTP model invocation."""
        if request.adapter_type and request.adapter_type not in self._supported_adapter_types:
            raise ValueError(
                f"request adapter_type {request.adapter_type!r} outside supported "
                f"{sorted(self._supported_adapter_types)}"
            )
        url = self.build_request_url(request)
        headers = self.build_request_headers(request, secret_resolver=secret_resolver)
        payload = self.build_request_payload(request)
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")

        try:
            http_resp = self._http_transport(url, headers, encoded, request.timeout_seconds)
        except AdapterTransportError as exc:
            if exc.model_id:
                raise
            raise AdapterTransportError(
                str(exc),
                failure_id=exc.failure_id,
                model_id=request.model_id,
                retryable=exc.retryable,
                status_code=exc.status_code,
                attempted_models=(request.model_id,),
                plain_english_guidance=exc.plain_english_guidance,
            ) from exc
        except TimeoutError as exc:
            raise AdapterTransportError(
                f"model slot {request.model_id!r} timed out after {request.timeout_seconds}s",
                failure_id="provider_timeout",
                model_id=request.model_id,
                retryable=True,
                attempted_models=(request.model_id,),
                plain_english_guidance=(
                    f"Model slot '{request.model_id}' timed out. Verify endpoint availability "
                    "or switch to another selectable slot in catalogs/models.json."
                ),
            ) from exc
        except (ConnectionError, OSError) as exc:
            safe_detail = _redact_raw_excerpt(str(exc))
            raise AdapterTransportError(
                f"model slot {request.model_id!r} unreachable: {safe_detail}",
                failure_id="model_unavailable",
                model_id=request.model_id,
                retryable=True,
                attempted_models=(request.model_id,),
                plain_english_guidance=(
                    f"Model slot '{request.model_id}' is offline or unreachable. "
                    "Start the configured local runtime or use a fallback slot in "
                    "catalogs/models.json."
                ),
            ) from exc
        if not (HTTP_OK_MIN <= http_resp.status_code <= HTTP_OK_MAX):
            safe_detail = _redact_raw_excerpt(http_resp.body)
            retry_after = _parse_retry_after_seconds(http_resp.headers)
            raise classify_http_status_error(
                http_resp.status_code,
                model_id=request.model_id,
                safe_detail=safe_detail,
                retry_after_seconds=retry_after,
            )

        delta, in_tokens, out_tokens, excerpt = self.parse_response_body(http_resp.body)
        return ModelInvocationResponse(
            model_id=request.model_id,
            delta=delta,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            latency_ms=http_resp.latency_ms,
            estimated_cost_usd=_estimate_response_cost(request, in_tokens, out_tokens),
            raw_text_redacted=excerpt,
        )
