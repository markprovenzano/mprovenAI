"""Thread-safe per-cycle budget tracker and compact summary formatter."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from adapters.budget_parts.resolver import BudgetCheckResult, CycleBudgetConfig
from mprovenAI.harness.runtime_policy import redact_payload_values


def _check_wall_and_tokens(
    cfg: CycleBudgetConfig, enabled: set[str], elapsed_s: float, total_tokens: int
) -> tuple[str, str] | None:
    if (
        "wall_clock_cap_reached" in enabled
        and cfg.max_wall_clock_seconds is not None
        and elapsed_s >= cfg.max_wall_clock_seconds
    ):
        return (
            "wall_clock_cap_reached",
            f"Wall-clock cap reached ({elapsed_s:.2f}s >= {cfg.max_wall_clock_seconds:.2f}s).",
        )
    if (
        "token_budget_reached" in enabled
        and cfg.max_total_tokens is not None
        and total_tokens >= cfg.max_total_tokens
    ):
        return (
            "token_budget_reached",
            f"Token budget reached ({total_tokens} >= {cfg.max_total_tokens} tok).",
        )
    return None


def _check_cost_latency_failures(
    cfg: CycleBudgetConfig,
    enabled: set[str],
    cost_usd: float,
    max_latency_ms: int,
    consecutive_failures: int,
) -> tuple[str, str] | None:
    if "cost_budget_reached" in enabled and cfg.max_cost_usd is not None:
        over = cost_usd > 0.0 if cfg.max_cost_usd == 0.0 else cost_usd >= cfg.max_cost_usd
        if over:
            return (
                "cost_budget_reached",
                f"Spend budget reached (${cost_usd:.4f} >= ${cfg.max_cost_usd:.4f}).",
            )
    if (
        "latency_cap_reached" in enabled
        and cfg.max_latency_ms is not None
        and max_latency_ms >= cfg.max_latency_ms
    ):
        return (
            "latency_cap_reached",
            f"Latency cap reached ({max_latency_ms}ms >= {cfg.max_latency_ms}ms).",
        )
    if (
        "consecutive_failure_cap_reached" in enabled
        and cfg.halt_on_consecutive_failures is not None
        and consecutive_failures >= cfg.halt_on_consecutive_failures
    ):
        return (
            "consecutive_failure_cap_reached",
            f"Consecutive failure cap reached ({consecutive_failures} >= "
            f"{cfg.halt_on_consecutive_failures}).",
        )
    return None


class CycleBudgetTracker:
    """Thread-safe deterministic budget, retry, and halt tracker for one bounded cycle."""

    def __init__(
        self,
        config: CycleBudgetConfig,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock or time.monotonic
        self._started = self._clock()
        self._lock = threading.Lock()
        self._iterations_used = 0
        self._retries_used = 0
        self._total_tokens_used = 0
        self._estimated_cost_usd = 0.0
        self._max_observed_latency_ms = 0
        self._consecutive_failures = 0
        self._skipped_items = 0
        self._halted = False
        self._halt_reason: str | None = None
        self._halt_detail = ""

    @property
    def config(self) -> CycleBudgetConfig:
        """Return the immutable guardrail configuration."""
        return self._config

    @property
    def halted(self) -> bool:
        """Return True once any deterministic guardrail has halted this cycle."""
        with self._lock:
            return self._halted

    @property
    def halt_reason(self) -> str | None:
        """Return the affirmative halt reason slug when halted, else None."""
        with self._lock:
            return self._halt_reason

    @property
    def halt_detail(self) -> str:
        """Return the compact plain-English halt detail when halted."""
        with self._lock:
            return self._halt_detail

    def check_before_call(self, *, is_retry: bool = False) -> BudgetCheckResult:
        """Evaluate every active ceiling ahead of an outbound call or attempt."""
        with self._lock:
            return self._evaluate_locked(is_retry=is_retry, check_iteration=True)

    def record_call(  # noqa: PLR0913
        self,
        *,
        tokens: int = 0,
        cost_usd: float = 0.0,
        latency_ms: int = 0,
        succeeded: bool = True,
        is_retry: bool = False,
        count_iteration: bool = True,
    ) -> BudgetCheckResult:
        """Account one completed call and evaluate post-call ceilings."""
        with self._lock:
            if count_iteration:
                self._iterations_used += 1
            if is_retry:
                self._retries_used += 1
            self._total_tokens_used += max(0, int(tokens))
            self._estimated_cost_usd = round(
                self._estimated_cost_usd + max(0.0, float(cost_usd)), 8
            )
            self._max_observed_latency_ms = max(self._max_observed_latency_ms, 0, int(latency_ms))
            self._consecutive_failures = 0 if succeeded else self._consecutive_failures + 1
            return self._evaluate_locked(is_retry=False, check_iteration=False)

    def note_skipped_item(self) -> None:
        """Increment count of queued items skipped cleanly after a cycle halt."""
        with self._lock:
            self._skipped_items += 1

    def remaining_wall_clock_seconds(self) -> float | None:
        """Return remaining wall-clock budget in seconds when the wall-clock cap is active."""
        cfg = self._config
        if (
            cfg.max_wall_clock_seconds is None
            or "wall_clock_cap_reached" not in cfg.halt_conditions
        ):
            return None
        with self._lock:
            elapsed = max(0.0, self._clock() - self._started)
            return max(0.0, float(cfg.max_wall_clock_seconds) - elapsed)

    def _elapsed_ms_locked(self) -> int:
        return max(0, int((self._clock() - self._started) * 1000))

    def _trip_locked(self, reason: str, detail: str) -> BudgetCheckResult:
        self._halted = True
        self._halt_reason = reason
        self._halt_detail = detail
        return BudgetCheckResult(allowed=False, halt_reason=reason, halt_detail=detail)

    def _evaluate_locked(self, *, is_retry: bool, check_iteration: bool) -> BudgetCheckResult:
        if self._halted:
            return BudgetCheckResult(False, self._halt_reason, self._halt_detail)
        cfg = self._config
        enabled = set(cfg.halt_conditions)
        if (
            check_iteration
            and "iteration_cap_reached" in enabled
            and cfg.max_iterations is not None
            and self._iterations_used >= cfg.max_iterations
        ):
            return self._trip_locked(
                "iteration_cap_reached",
                f"Iteration cap reached ({self._iterations_used} >= {cfg.max_iterations}).",
            )
        if (
            is_retry
            and "retry_cap_reached" in enabled
            and cfg.max_retries is not None
            and self._retries_used >= cfg.max_retries
        ):
            return self._trip_locked(
                "retry_cap_reached",
                f"Retry cap reached ({self._retries_used} >= {cfg.max_retries}).",
            )
        elapsed_s = max(0.0, self._clock() - self._started)
        tripped = _check_wall_and_tokens(
            cfg, enabled, elapsed_s, self._total_tokens_used
        ) or _check_cost_latency_failures(
            cfg,
            enabled,
            self._estimated_cost_usd,
            self._max_observed_latency_ms,
            self._consecutive_failures,
        )
        return self._trip_locked(*tripped) if tripped else BudgetCheckResult(allowed=True)

    def to_trajectory_budget_halt(self) -> dict[str, Any]:
        """Return a schema-valid ``rl_trajectory_record.budget_halt`` object."""
        with self._lock:
            return {
                "halted": self._halted,
                "halt_reason": self._halt_reason,
                "policy_id": self._config.policy_id,
                "iterations_used": self._iterations_used,
                "retries_used": self._retries_used,
                "total_tokens_used": self._total_tokens_used,
                "estimated_cost_usd": round(self._estimated_cost_usd, 6),
                "elapsed_ms": self._elapsed_ms_locked(),
                "consecutive_failures": self._consecutive_failures,
            }

    def snapshot(self) -> dict[str, Any]:
        """Return a compact, secret- and PII-redacted guardrail status summary."""
        with self._lock:
            payload: dict[str, Any] = {
                "policy_id": self._config.policy_id,
                "halted": self._halted,
                "halt_reason": self._halt_reason,
                "halt_detail": self._halt_detail,
                "skipped_items": self._skipped_items,
                "usage": {
                    "iterations_used": self._iterations_used,
                    "retries_used": self._retries_used,
                    "total_tokens_used": self._total_tokens_used,
                    "estimated_cost_usd": round(self._estimated_cost_usd, 6),
                    "elapsed_ms": self._elapsed_ms_locked(),
                    "max_observed_latency_ms": self._max_observed_latency_ms,
                    "consecutive_failures": self._consecutive_failures,
                },
                "limits": {
                    "max_iterations": self._config.max_iterations,
                    "max_retries": self._config.max_retries,
                    "max_wall_clock_seconds": self._config.max_wall_clock_seconds,
                    "max_latency_ms": self._config.max_latency_ms,
                    "max_total_tokens": self._config.max_total_tokens,
                    "max_cost_usd": self._config.max_cost_usd,
                    "halt_on_consecutive_failures": self._config.halt_on_consecutive_failures,
                },
            }
        return dict(redact_payload_values(payload, redact_pii=True))


def format_budget_summary_lines(snapshot: Mapping[str, Any] | None) -> list[str]:
    """Render concise plain-English budget guardrail status lines for CLI summaries."""
    if not isinstance(snapshot, Mapping):
        return []
    usage = snapshot.get("usage")
    if not isinstance(usage, Mapping):
        return []
    halted = bool(snapshot.get("halted", False))
    reason = str(snapshot.get("halt_reason") or "").strip()
    detail = str(snapshot.get("halt_detail") or "").strip()
    state = f"HALTED ({reason})" if halted and reason else ("HALTED" if halted else "within_budget")
    lines = [
        f"Budget guardrails: {state} | iter={int(usage.get('iterations_used', 0))} "
        f"retries={int(usage.get('retries_used', 0))} "
        f"tok={int(usage.get('total_tokens_used', 0))} "
        f"cost=${float(usage.get('estimated_cost_usd', 0.0)):.4f} "
        f"elapsed={int(usage.get('elapsed_ms', 0))}ms"
    ]
    if halted and detail:
        lines.append(f"Halt detail: {detail}")
    skipped = int(snapshot.get("skipped_items") or 0)
    if skipped > 0:
        lines.append(f"Skipped queued items after halt: {skipped}")
    return lines


__all__ = ["CycleBudgetTracker", "format_budget_summary_lines"]
