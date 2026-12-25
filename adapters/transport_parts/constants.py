"""HTTP transport constants, response records, and redaction patterns."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

ALLOWED_HTTP_SCHEMES: frozenset[str] = frozenset({"http", "https"})
OPENAI_COMPATIBLE_ADAPTER_TYPES: frozenset[str] = frozenset(
    {"openai_compatible", "ollama", "litellm", "vllm"}
)
DEFAULT_API_PATH = "/chat/completions"
DEFAULT_AUTH_HEADER = "Authorization"
DEFAULT_AUTH_SCHEME = "Bearer"
DEFAULT_USER_AGENT = "mprovenAI/0.1.0 (catalog-transport)"
DEFAULT_SYSTEM_INSTRUCTION = (
    "Return one JSON object conforming to the step_decision schema with affirmative wording."
)
HTTP_OK_MIN = 200
HTTP_OK_MAX = 299
HTTP_UNAUTHORIZED = 401
HTTP_PAYMENT_REQUIRED = 402
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_METHOD_NOT_ALLOWED = 405
HTTP_TIMEOUT = 408
HTTP_GONE = 410
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVICE_UNAVAILABLE = 503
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
    r"|gsk_[A-Za-z0-9]{16,}"
    r"|nvapi-[A-Za-z0-9_-]{16,}"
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
    quota_headers: Mapping[str, str] = field(default_factory=dict)


HttpTransportCallable = Callable[
    [str, Mapping[str, str], bytes, int],
    HttpTransportResponse,
]
HttpProbeCallable = Callable[
    [str, Mapping[str, str], int],
    HttpTransportResponse,
]
DEFAULT_HEALTH_PATH = "/models"
DEFAULT_HEALTH_PATHS: tuple[str, ...] = ("/models", "/v1/models", "/api/tags", "/")
PROBE_FALLBACK_STATUS_CODES: frozenset[int] = frozenset({HTTP_NOT_FOUND, HTTP_METHOD_NOT_ALLOWED})
DEFAULT_PROBE_TIMEOUT_SECONDS = 5  # safety-invariant: bounded HTTP GET probe timeout
