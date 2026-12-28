"""Secret and PII redaction for runtime text, payloads, and telemetry records."""

import re
from collections.abc import Mapping
from typing import Any

from mprovenAI.harness.code_checks import (
    PII_PATTERNS,
    SECRET_PATTERNS,
    scan_text_for_pii,
    scan_text_for_secrets,
)
from mprovenAI.harness.policy.support import _iter_payload_strings

PROVIDER_ORG_ID_PATTERN = r"\borg_[A-Za-z0-9]{16,}\b"


def redact_secret_text(text: str) -> str:
    """Redact known credential and provider organization ID patterns from arbitrary text."""
    cleaned = re.sub(PROVIDER_ORG_ID_PATTERN, "[REDACTED_ORG_ID]", text)
    for _label, pattern in SECRET_PATTERNS:
        cleaned = re.sub(pattern, "[REDACTED]", cleaned)
    return cleaned


def redact_pii_text(text: str) -> str:
    """Redact known PII patterns from arbitrary text."""
    cleaned = text
    for _label, pattern in PII_PATTERNS:
        cleaned = re.sub(pattern, "[REDACTED_PII]", cleaned)
    return cleaned


def redact_sensitive_text(text: str, *, redact_pii: bool = True) -> str:
    """Redact credentials and optional PII patterns from ``text``."""
    cleaned = redact_secret_text(text)
    return redact_pii_text(cleaned) if redact_pii else cleaned


def redact_payload_values(payload: Any, *, redact_pii: bool = True) -> Any:
    """Recursively redact strings in nested mappings and lists without mutating input."""
    if isinstance(payload, str):
        return redact_sensitive_text(payload, redact_pii=redact_pii)
    if isinstance(payload, Mapping):
        return {
            key: redact_payload_values(val, redact_pii=redact_pii) for key, val in payload.items()
        }
    if isinstance(payload, list):
        return [redact_payload_values(item, redact_pii=redact_pii) for item in payload]
    return payload


def scan_payload_sensitive_data(payload: Any, *, check_pii: bool = True) -> list[str]:
    """Return unredacted secret and optional PII labels found anywhere inside ``payload``."""
    secret_hits: list[str] = []
    pii_hits: list[str] = []
    for text in _iter_payload_strings(payload):
        secret_hits.extend(f"secret:{label}" for label in scan_text_for_secrets(text))
        if check_pii:
            pii_hits.extend(f"pii:{label}" for label in scan_text_for_pii(text))
    return list(dict.fromkeys([*secret_hits, *pii_hits]))


def verify_telemetry_redaction(
    record: Mapping[str, Any],
    *,
    check_pii: bool = True,
) -> list[str]:
    """Verify an emitted telemetry payload is free of unredacted secrets and PII."""
    return scan_payload_sensitive_data(record, check_pii=check_pii)
