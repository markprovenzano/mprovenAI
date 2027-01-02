"""Generic catalog-driven HTTP transport adapter implementing ``adapters.ModelAdapter``.

Lives strictly outside ``src/mprovenAI/`` to preserve the layered Adapter boundary.
Accepts all model identifiers, endpoints, API paths, auth headers, sampling bounds,
and pricing rates purely from ``catalogs/models.json`` and ``ModelInvocationRequest``
with zero hardcoded model names or routing choices.

Focused helpers live under ``adapters/transport_parts`` and stay re-exported here.
"""

from __future__ import annotations

import sys as _sys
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
from adapters.transport_parts import (
    _SECRET_LIKE_RE,
    ALLOWED_HTTP_SCHEMES,
    DEFAULT_API_PATH,
    DEFAULT_AUTH_HEADER,
    DEFAULT_AUTH_SCHEME,
    DEFAULT_HEALTH_PATH,
    DEFAULT_HEALTH_PATHS,
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    DEFAULT_SYSTEM_INSTRUCTION,
    DEFAULT_USER_AGENT,
    HTTP_FORBIDDEN,
    HTTP_GATEWAY_TIMEOUT,
    HTTP_METHOD_NOT_ALLOWED,
    HTTP_NOT_FOUND,
    HTTP_OK_MAX,
    HTTP_OK_MIN,
    HTTP_SERVER_ERROR_MIN,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_TIMEOUT,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    MAX_RAW_TEXT_CHARS,
    OPENAI_COMPATIBLE_ADAPTER_TYPES,
    PROBE_FALLBACK_STATUS_CODES,
    TOKENS_PER_MILLION,
    GenericCatalogModelAdapter,
    HttpProbeCallable,
    HttpTransportCallable,
    HttpTransportResponse,
    _extract_content_and_usage,
    _redact_raw_excerpt,
    _strip_json_fence,
    check_endpoint_secret_vars_readiness,
    classify_http_status_error,
    extract_endpoint_var_names,
    is_valid_http_endpoint,
    merge_http_headers,
    normalize_endpoint_secret_vars,
    resolve_endpoint_url_template,
    resolve_probe_paths,
    rewrite_endpoint_secret_vars_backend,
    scrub_resolved_secrets,
    scrub_resolved_secrets_in_payload,
    urllib_http_get_probe,
    urllib_http_transport,
)
from adapters.transport_parts.namespace import (
    bind_transport_facade as _bind_transport_facade,
)

__all__ = [
    "ALLOWED_HTTP_SCHEMES",
    "DEFAULT_API_PATH",
    "DEFAULT_AUTH_HEADER",
    "DEFAULT_AUTH_SCHEME",
    "DEFAULT_HEALTH_PATH",
    "DEFAULT_HEALTH_PATHS",
    "DEFAULT_PROBE_TIMEOUT_SECONDS",
    "DEFAULT_SYSTEM_INSTRUCTION",
    "DEFAULT_USER_AGENT",
    "HTTP_FORBIDDEN",
    "HTTP_GATEWAY_TIMEOUT",
    "HTTP_METHOD_NOT_ALLOWED",
    "HTTP_NOT_FOUND",
    "HTTP_OK_MAX",
    "HTTP_OK_MIN",
    "HTTP_SERVER_ERROR_MIN",
    "HTTP_TIMEOUT",
    "HTTP_SERVICE_UNAVAILABLE",
    "HTTP_TOO_MANY_REQUESTS",
    "HTTP_UNAUTHORIZED",
    "MAX_RAW_TEXT_CHARS",
    "OPENAI_COMPATIBLE_ADAPTER_TYPES",
    "PROBE_FALLBACK_STATUS_CODES",
    "REDACTED_SECRET_PLACEHOLDER",
    "TOKENS_PER_MILLION",
    "AdapterTransportError",
    "GenericCatalogModelAdapter",
    "HttpProbeCallable",
    "HttpTransportCallable",
    "HttpTransportResponse",
    "ModelInvocationRequest",
    "ModelInvocationResponse",
    "SecretResolver",
    "_SECRET_LIKE_RE",
    "_extract_content_and_usage",
    "_redact_raw_excerpt",
    "_strip_json_fence",
    "check_endpoint_secret_vars_readiness",
    "classify_http_status_error",
    "extract_endpoint_var_names",
    "is_valid_http_endpoint",
    "merge_http_headers",
    "normalize_endpoint_secret_vars",
    "parse_secret_ref",
    "resolve_endpoint_url_template",
    "resolve_probe_paths",
    "rewrite_endpoint_secret_vars_backend",
    "scrub_resolved_secrets",
    "scrub_resolved_secrets_in_payload",
    "urllib_error",
    "urllib_http_get_probe",
    "urllib_http_transport",
    "urllib_parse",
    "urllib_request",
    "validate_secret_ref_setup",
]

_bind_transport_facade(_sys.modules[__name__])
