"""One bounded ``AuditVerdict`` repair retry, then one distinct-checker failover."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from .verdict import validate_audit_verdict

InvokeSlot = Callable[[str, str, str, str, Mapping[str, Any]], dict[str, Any]]
ResolveNext = Callable[
    [str, Mapping[str, Any], Mapping[str, Any]],
    tuple[str, dict[str, Any]] | None,
]
Recoverable = Callable[[Mapping[str, Any] | None], bool]
Degrade = Callable[[Mapping[str, Any] | None, str], dict[str, Any] | None]

_REPAIR_LEAD = (
    "Revise the prior AuditVerdict into one strict JSON object that satisfies "
    "validate_audit_verdict. Resolve each consistency finding below:"
)


class RoleAttemptHooks(NamedTuple):
    """Callables that keep slot invocation and HTTP failover inside ``loop_fallback``."""

    invoke_slot: InvokeSlot
    resolve_next: ResolveNext
    recoverable: Recoverable
    degrade: Degrade


def build_audit_verdict_repair_input(original_input: str, findings: list[str]) -> str:
    """Append exact ``validate_audit_verdict`` findings to the checker input."""
    bullets = "\n".join(f"- {item}" for item in findings)
    base = original_input.rstrip()
    return f"{base}\n\n{_REPAIR_LEAD}\n{bullets}"


def _remember_attempt(state: dict[str, Any], slot_id: str) -> None:
    """Record ``slot_id`` once in attempt order."""
    clean_id = slot_id.strip()
    if clean_id and clean_id not in state["attempted_models"]:
        state["attempted_models"].append(clean_id)


def _role_prompt(role: str, state: Mapping[str, Any], ctx: Mapping[str, Any]) -> tuple[str, str]:
    """Return the prompt and input payload for ``role``."""
    if role == "drafter":
        return str(ctx["prompt"]), str(ctx["input_text"])
    return str(ctx["checker_prompt"]), str(state["checker_input"])


def _tag_repair(report: Mapping[str, Any], findings: list[str], outcome: str) -> dict[str, Any]:
    """Copy ``report`` with bounded-repair provenance for later classification."""
    tagged = dict(report)
    tagged["audit_verdict_repair"] = {
        "attempted": True,
        "outcome": outcome,
        "findings": list(findings),
    }
    return tagged


def _verdict_is_consistent(report: Mapping[str, Any]) -> bool:
    """Return True when an ok report carries a consistent ``AuditVerdict``."""
    return report.get("status") == "ok" and not validate_audit_verdict(report.get("parsed_json"))


def _failover_distinct_checker(
    current_slot: str,
    findings: list[str],
    state: dict[str, Any],
    ctx: Mapping[str, Any],
    hooks: RoleAttemptHooks,
) -> tuple[str, dict[str, Any]] | None:
    """Invoke the next healthy distinct checker once when the slot is unpinned."""
    if ctx.get("checker_slot_id") is not None:
        return None
    state["failed_slots"].add(current_slot)
    candidate = hooks.resolve_next("mismatch_checker", state, ctx)
    if candidate is None:
        return None
    next_slot, summary = candidate
    if not next_slot.strip() or next_slot.strip() == current_slot.strip():
        return None
    state["routing"]["checker"] = summary
    state["failover_occurred"] = True
    _remember_attempt(state, next_slot)
    follow = hooks.invoke_slot(
        next_slot,
        "mismatch_checker",
        str(ctx["checker_prompt"]),
        str(state["checker_input"]),
        ctx,
    )
    outcome = "failover" if _verdict_is_consistent(follow) else "unresolved"
    return next_slot, _tag_repair(follow, findings, outcome)


def _repair_inconsistent_verdict(
    current_slot: str,
    report: Mapping[str, Any],
    state: dict[str, Any],
    ctx: Mapping[str, Any],
    hooks: RoleAttemptHooks,
) -> tuple[str, dict[str, Any]]:
    """Apply one repair retry, then one distinct-checker failover when the slot is unpinned."""
    if not ctx.get("expect_audit_verdict"):
        return current_slot, dict(report)
    findings = validate_audit_verdict(report.get("parsed_json"))
    if not findings:
        return current_slot, dict(report)
    payload = build_audit_verdict_repair_input(str(state.get("checker_input") or ""), findings)
    repaired = hooks.invoke_slot(
        current_slot,
        "mismatch_checker",
        str(ctx["checker_prompt"]),
        payload,
        ctx,
    )
    if _verdict_is_consistent(repaired):
        return current_slot, _tag_repair(repaired, findings, "repaired")
    failover = _failover_distinct_checker(current_slot, findings, state, ctx, hooks)
    if failover is not None:
        return failover
    return current_slot, _tag_repair(repaired, findings, "unresolved")


def _advance_http_failover(
    current_slot: str,
    routing_key: str,
    state: dict[str, Any],
    ctx: Mapping[str, Any],
    hooks: RoleAttemptHooks,
) -> str | None:
    """Mark the current slot degraded and return the next healthy candidate when present."""
    state["failed_slots"].add(current_slot)
    state["working_usage"] = hooks.degrade(state["working_usage"], current_slot)
    candidate = hooks.resolve_next(state["active_role"], state, ctx)
    if candidate is None:
        return None
    next_slot, summary = candidate
    state["routing"][routing_key] = summary
    state["failover_occurred"] = True
    return next_slot


def run_role_with_bounded_verdict_repair(
    role: str,
    initial_slot: str,
    state: dict[str, Any],
    ctx: Mapping[str, Any],
    hooks: RoleAttemptHooks,
) -> tuple[str, dict[str, Any]]:
    """Run one role with HTTP failover and one bounded checker ``AuditVerdict`` repair."""
    current_slot = initial_slot
    is_drafter = role == "drafter"
    pinned = ctx["drafter_slot_id"] if is_drafter else ctx["checker_slot_id"]
    routing_key = "drafter" if is_drafter else "checker"
    state["active_role"] = role
    while True:
        _remember_attempt(state, current_slot)
        prompt_text, input_payload = _role_prompt(role, state, ctx)
        report = hooks.invoke_slot(current_slot, role, prompt_text, input_payload, ctx)
        if report.get("status") == "ok" and role == "mismatch_checker":
            return _repair_inconsistent_verdict(current_slot, report, state, ctx, hooks)
        if report.get("status") == "ok":
            return current_slot, dict(report)
        if pinned is not None or not hooks.recoverable(report):
            return current_slot, report
        advanced = _advance_http_failover(current_slot, routing_key, state, ctx, hooks)
        if advanced is None:
            return current_slot, report
        current_slot = advanced
