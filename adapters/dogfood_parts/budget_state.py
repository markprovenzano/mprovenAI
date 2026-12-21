"""Per-cycle budget guardrail helpers for the autonomous dogfood builder loop."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetConfig, CycleBudgetTracker, resolve_cycle_budget


def init_dogfood_budget_tracker(  # noqa: PLR0913
    *,
    budget_tracker: CycleBudgetTracker | None,
    budget_config: CycleBudgetConfig | Mapping[str, Any] | None,
    harness_id: str,
    resilience_policy_id: str | None,
    resilience_catalog_path: Path,
    harnesses_catalog_path: Path,
) -> CycleBudgetTracker:
    """Resolve or reuse a ``CycleBudgetTracker`` for one bounded dogfood cycle."""
    if budget_tracker is not None:
        return budget_tracker
    resolved = resolve_cycle_budget(
        harness_id=harness_id,
        resilience_policy_id=resilience_policy_id,
        budget_config=budget_config,
        resilience_catalog_path=resilience_catalog_path,
        harnesses_catalog_path=harnesses_catalog_path,
    )
    return CycleBudgetTracker(resolved)


def record_draft_budget(
    tracker: CycleBudgetTracker,
    draft: Mapping[str, Any],
    *,
    is_retry: bool,
) -> None:
    """Account drafter token, cost, latency, and status signals on ``tracker``."""
    in_tok = int(draft.get("input_tokens") or 0)
    out_tok = int(draft.get("output_tokens") or 0)
    total_tok = int(draft.get("total_tokens") or (in_tok + out_tok))
    cost = float(draft.get("estimated_cost_usd") or 0.0)
    latency = int(draft.get("latency_ms") or 0)
    succeeded = not bool(draft.get("error"))
    tracker.record_call(
        tokens=total_tok,
        cost_usd=cost,
        latency_ms=latency,
        succeeded=succeeded,
        is_retry=is_retry,
    )


def attach_dogfood_budget(
    result: dict[str, Any], tracker: CycleBudgetTracker | None
) -> dict[str, Any]:
    """Attach redacted budget guardrail status to a dogfood builder result."""
    if tracker is None:
        return result
    updated = dict(result)
    updated["budget_guardrails"] = tracker.snapshot()
    updated["halted"] = tracker.halted
    updated["halt_reason"] = tracker.halt_reason
    return updated


def budget_halt_summary(tracker: CycleBudgetTracker) -> str:
    """Format an affirmative plain-English halt summary for dogfood output."""
    reason = tracker.halt_reason or "budget_cap_reached"
    detail = tracker.halt_detail or f"Guardrail ceiling reached ({reason})."
    return f"Dogfood cycle halted cleanly ({reason}): {detail} Workspace state preserved."


def trajectory_budget_halt_from_result(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Extract a schema-valid ``budget_halt`` object from a dogfood result mapping."""
    budget = result.get("budget_guardrails")
    if not isinstance(budget, Mapping):
        return None
    raw_usage = budget.get("usage")
    usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
    return {
        "halted": bool(budget.get("halted", False)),
        "halt_reason": budget.get("halt_reason"),
        "policy_id": budget.get("policy_id"),
        "iterations_used": int(usage.get("iterations_used", 0) or 0),
        "retries_used": int(usage.get("retries_used", 0) or 0),
        "total_tokens_used": int(usage.get("total_tokens_used", 0) or 0),
        "estimated_cost_usd": float(usage.get("estimated_cost_usd", 0.0) or 0.0),
        "elapsed_ms": int(usage.get("elapsed_ms", 0) or 0),
        "consecutive_failures": int(usage.get("consecutive_failures", 0) or 0),
    }


def settle_non_verified_outcome(
    state: Mapping[str, Any],
    *,
    max_attempts: int,
    tracker: CycleBudgetTracker,
    shared: Mapping[str, Any],
    build_result: Any,
) -> dict[str, Any]:
    """Build the redacted result mapping for halted, blocked, unverified, or exhausted loops."""
    outcome = str(state["outcome"])
    attempts, verif = state["attempts"], state["last_verification"]
    if outcome == "halted":
        return build_result(
            "halted",
            budget_halt_summary(tracker),
            attempts,
            max_attempts,
            verification=verif,
            rolled_back=True,
            **shared,
        )
    if outcome == "unverified_claims":
        claim = state.get("claim_verification")
        summary = str((claim if isinstance(claim, Mapping) else {}).get("summary", "")).strip()
        msg = summary or "Claim verification recorded unverified claims; workspace rolled back."
        return build_result(
            "blocked", msg, attempts, max_attempts, verification=verif, rolled_back=True, **shared
        )
    blocked = outcome == "blocked"
    detail = "; ".join(state.get("violations", ()))
    exhausted_msg = (
        f"Self-repair cap reached after {max_attempts} attempt(s); workspace rolled back."
    )
    msg = (
        f"Candidate patch blocked by workspace boundary policy: {detail}"
        if blocked
        else exhausted_msg
    )
    return build_result(
        "blocked" if blocked else "exhausted",
        msg,
        attempts,
        max_attempts,
        verification=verif,
        rolled_back=not blocked,
        **shared,
    )


def draft_attempt_with_budget(  # noqa: PLR0913
    idx: int,
    ctx: Mapping[str, Any],
    *,
    drafter_cb: Any,
    draft_fn: Any,
    draft_cfg: Mapping[str, Any],
    tracker: CycleBudgetTracker | None,
) -> tuple[Mapping[str, Any] | None, bool]:
    """Check budget ahead of drafting, invoke drafter, record usage, and flag halt."""
    if tracker is not None and not tracker.check_before_call(is_retry=idx > 1).allowed:
        return None, True
    draft = drafter_cb(ctx) if drafter_cb else draft_fn(ctx, draft_cfg)
    if tracker is not None:
        record_draft_budget(tracker, draft, is_retry=idx > 1)
        if tracker.halted:
            return draft, True
    return draft, False


def extract_trajectory_budget_fields(
    result: Mapping[str, Any], verif: Mapping[str, Any]
) -> tuple[list[str], int, float, dict[str, Any] | None]:
    """Collect failure IDs, latency, cost, and optional ``budget_halt`` for trajectory logs."""
    fids = [str(i).strip() for i in (verif.get("failed_checks") or ()) if str(i).strip()]
    budget_halt = trajectory_budget_halt_from_result(result)
    if result.get("halted") and (halt_reason := str(result.get("halt_reason") or "").strip()):
        fids = list(dict.fromkeys([*fids, "budget_cap_reached", halt_reason]))
    b_elapsed = int(budget_halt["elapsed_ms"]) if budget_halt else 0
    b_cost = float(budget_halt["estimated_cost_usd"]) if budget_halt else 0.0
    latency = int(verif.get("duration_ms", 0) or b_elapsed)
    return fids, latency, b_cost, budget_halt


def collect_dogfood_models(result: Mapping[str, Any]) -> tuple[str | None, list[str]]:
    """Extract last selected drafter slot and unique attempted slots from a dogfood report."""
    selected: str | None = None
    attempted: list[str] = []
    for entry in result.get("attempts") or ():
        if not isinstance(entry, Mapping):
            continue
        if isinstance(entry.get("drafter_slot_id"), str) and entry["drafter_slot_id"].strip():
            selected = entry["drafter_slot_id"].strip()
        raw_models = entry.get("attempted_models")
        if isinstance(raw_models, list | tuple):
            attempted.extend(c for m in raw_models if (c := str(m).strip()) and c not in attempted)
    return selected, attempted


def _append_unique(items: list[str], value: Any) -> None:
    if isinstance(value, str) and value.strip() and value.strip() not in items:
        items.append(value.strip())


def _extend_unique(items: list[str], raw_values: Any) -> None:
    if isinstance(raw_values, list | tuple):
        for val in raw_values:
            _append_unique(items, val)


def collect_dogfood_cli_models(result: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Collect unique selected and attempted slot IDs for dogfood CLI summary cards."""
    selected: list[str] = []
    attempted: list[str] = []
    raw_attempts = result.get("attempts")
    for entry in raw_attempts if isinstance(raw_attempts, list | tuple) else ():
        if isinstance(entry, Mapping):
            _append_unique(selected, entry.get("drafter_slot_id"))
            _extend_unique(attempted, entry.get("attempted_models"))
    verdict = result.get("checker_verdict")
    if isinstance(verdict, Mapping):
        routing = verdict.get("routing")
        if isinstance(routing, Mapping):
            for role_key in ("drafter", "checker"):
                role_meta = routing.get(role_key)
                if isinstance(role_meta, Mapping):
                    _append_unique(selected, role_meta.get("model_id"))
        metrics = verdict.get("metrics")
        if isinstance(metrics, Mapping):
            _extend_unique(attempted, metrics.get("attempted_models"))
    return selected, attempted


def add_dogfood_budget_args(parser: Any) -> None:
    """Register optional per-cycle budget guardrail flags on the dogfood CLI parser."""
    parser.add_argument(
        "--max-wall-clock", type=float, default=None, metavar="SEC", help="Wall-clock seconds cap."
    )
    parser.add_argument(
        "--max-tokens", type=int, default=None, metavar="N", help="Cumulative token budget cap."
    )
    parser.add_argument(
        "--max-cost-usd", type=float, default=None, metavar="USD", help="Cumulative USD spend cap."
    )
    parser.add_argument(
        "--max-latency-ms", type=int, default=None, metavar="MS", help="Single-call latency cap."
    )
    parser.add_argument(
        "--max-consecutive-failures",
        type=int,
        default=None,
        metavar="N",
        help="Consecutive failure halt cap.",
    )


def extract_dogfood_budget_overrides(args: Any) -> dict[str, Any]:
    """Extract non-None dogfood CLI budget guardrail overrides into a config mapping."""
    raw = {
        "max_wall_clock_seconds": getattr(args, "max_wall_clock", None),
        "max_total_tokens": getattr(args, "max_tokens", None),
        "max_cost_usd": getattr(args, "max_cost_usd", None),
        "max_latency_ms": getattr(args, "max_latency_ms", None),
        "halt_on_consecutive_failures": getattr(args, "max_consecutive_failures", None),
    }
    return {k: v for k, v in raw.items() if v is not None}


__all__ = [
    "add_dogfood_budget_args",
    "attach_dogfood_budget",
    "budget_halt_summary",
    "collect_dogfood_cli_models",
    "collect_dogfood_models",
    "draft_attempt_with_budget",
    "extract_dogfood_budget_overrides",
    "extract_trajectory_budget_fields",
    "init_dogfood_budget_tracker",
    "record_draft_budget",
    "settle_non_verified_outcome",
    "trajectory_budget_halt_from_result",
]
