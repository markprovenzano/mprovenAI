"""Typed canonical drain item outcome enum and zero-HTTP run accounting helpers."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

_ZERO_HTTP_SKIP_FLAGS: tuple[str, ...] = (
    "skipped_pool_cooling",
    "skipped_slot_timeout_cooling",
    "skipped_variant_quarantined",
)
_ZERO_HTTP_SKIP_CLASSES: frozenset[str] = frozenset(
    {"SKIPPED_POOL_COOLING", "SKIPPED_SLOT_TIMEOUT_COOLING", "SKIPPED_VARIANT_QUARANTINED"}
)


class DrainOutcome(StrEnum):
    """Canonical outcomes emitted by ``run_drain_wave_item``."""

    DONE = "done"
    FAILED = "failed"
    HALTED = "halted"
    CHECKER_SKIPPED = "checker_skipped"
    SKIP = "skip"
    POST_RESET_SKIP = "post_reset_skip"


def parse_drain_outcome(value: DrainOutcome | str) -> DrainOutcome:
    """Coerce a canonical drain outcome string or ``DrainOutcome`` member fail-closed."""
    return value if isinstance(value, DrainOutcome) else DrainOutcome(value)


def did_run_invoke_provider(run: Mapping[str, Any]) -> bool:
    """Return True when an eval run invoked a provider rather than skipping locally."""
    reason = str(run.get("failure_reason") or "").strip().lower()
    if (
        any(bool(run.get(flag)) for flag in _ZERO_HTTP_SKIP_FLAGS)
        or reason in _ZERO_HTTP_SKIP_FLAGS
        or str(run.get("fault_class") or "").strip().upper() in _ZERO_HTTP_SKIP_CLASSES
    ):
        return False
    is_checker = (
        bool(run.get("checker_infra"))
        or str(run.get("fault_owner") or "").strip().lower() == "checker"
        or str(run.get("fault_role") or "").strip().lower() == "checker"
    )
    if reason == "checker_unavailable" or (
        is_checker and "checker_unavailable" in (run.get("checker_failure_ids") or ())
    ):
        tokens = int(run.get("total_tokens") or 0) or (
            int(run.get("input_tokens") or 0) + int(run.get("output_tokens") or 0)
        )
        return (
            tokens > 0
            or int(run.get("latency_ms") or 0) > 0
            or run.get("last_http_status") is not None
        )
    return True


__all__ = ["DrainOutcome", "did_run_invoke_provider", "parse_drain_outcome"]
