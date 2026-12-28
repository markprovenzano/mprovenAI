"""One bounded ``AuditVerdict`` repair retry, then one distinct-checker failover."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

from .budget_hook import record_role_call_budget
from .model_lineage import evaluate_slot_pair_diversity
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


def _budget_blocked_report(slot_id: str, role: str, reason: str, detail: str) -> dict[str, Any]:
    """Return a clean halted role report when a budget guardrail blocks a call."""
    return {
        "status": "halted",
        "role": role,
        "model_id": slot_id,
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 0,
        "estimated_cost_usd": 0.0,
        "output_text": "",
        "parsed_json": None,
        "error": {"failure_id": reason, "status_code": None, "detail": detail},
        "guidance": detail,
    }


def _invoke_with_budget(  # noqa: PLR0913
    slot_id: str,
    role: str,
    prompt_text: str,
    input_payload: str,
    *,
    ctx: Mapping[str, Any],
    hooks: RoleAttemptHooks,
    is_retry: bool = False,
) -> dict[str, Any]:
    tracker = ctx.get("budget_tracker")
    if tracker is not None:
        check = tracker.check_before_call(is_retry=is_retry)
        if not check.allowed:
            return _budget_blocked_report(
                slot_id,
                role,
                str(check.halt_reason or "budget_cap_reached"),
                check.halt_detail or "Cycle budget ceiling reached.",
            )
    report = hooks.invoke_slot(slot_id, role, prompt_text, input_payload, ctx)
    record_role_call_budget(tracker, report, is_retry=is_retry)
    return report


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
    follow = _invoke_with_budget(
        next_slot,
        "mismatch_checker",
        str(ctx["checker_prompt"]),
        str(state["checker_input"]),
        ctx=ctx,
        hooks=hooks,
        is_retry=True,
    )
    if follow.get("status") == "halted":
        return next_slot, follow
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
    repaired = _invoke_with_budget(
        current_slot,
        "mismatch_checker",
        str(ctx["checker_prompt"]),
        payload,
        ctx=ctx,
        hooks=hooks,
        is_retry=True,
    )
    if repaired.get("status") == "halted":
        return current_slot, repaired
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
    attempt_idx = 0
    while True:
        _remember_attempt(state, current_slot)
        prompt_text, input_payload = _role_prompt(role, state, ctx)
        report = _invoke_with_budget(
            current_slot,
            role,
            prompt_text,
            input_payload,
            ctx=ctx,
            hooks=hooks,
            is_retry=attempt_idx > 0,
        )
        attempt_idx += 1
        if report.get("status") == "halted":
            return current_slot, report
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


def clone_usage_snapshot(usage_snapshot: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return a copied ``usage_snapshot`` with copied per-slot model entries."""
    if not isinstance(usage_snapshot, Mapping):
        return None
    raw = usage_snapshot.get("models")
    models = (
        [dict(e) if isinstance(e, Mapping) else e for e in raw]
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes)
        else raw
    )
    return (
        {**usage_snapshot, "models": models} if "models" in usage_snapshot else dict(usage_snapshot)
    )


def extract_models_list(
    container: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> list[Mapping[str, Any]]:
    """Return normalized model entry mappings from a catalog dict or sequence."""
    raw = container.get("models", []) if isinstance(container, Mapping) else container
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [entry for entry in raw if isinstance(entry, Mapping)]


def effective_distinct_checker(
    prefer_distinct: bool,
    checker_slot_id: str | None,
    auto_probed: bool,
    usage_snapshot: Mapping[str, Any] | None,
) -> bool:
    """Allow single ready slot reuse when live health readings show at most one healthy slot."""
    if not (prefer_distinct and checker_slot_id is None):
        return prefer_distinct
    if not auto_probed and not isinstance(usage_snapshot, Mapping):
        return prefer_distinct
    return (
        sum(1 for m in extract_models_list(usage_snapshot) if m.get("health_status") == "healthy")
        > 1
    )


def evaluate_loop_pair_diversity(
    drafter_report: Mapping[str, Any],
    checker_slot: str,
    loaded_models: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    *,
    checker_upstream: str | None = None,
    allow_same_family: bool = False,
) -> list[str]:
    """Run ``distinct_model_family_gate`` before invoking a mismatch checker in the loop."""
    if allow_same_family:
        return []
    if not checker_slot:
        return [
            "distinct_model_family_gate: zero distinct-provider and distinct-family "
            "checker slots are available; pass --allow-same-family to opt in"
        ]
    by_id = {str(e.get("model_id") or "").strip(): e for e in extract_models_list(loaded_models)}
    d_id = str(drafter_report.get("model_id") or "").strip()
    return evaluate_slot_pair_diversity(
        by_id.get(d_id, {"model_id": d_id, "provider": drafter_report.get("provider")}),
        by_id.get(checker_slot, {"model_id": checker_slot}),
        drafter_upstream=str(drafter_report.get("upstream_model") or "") or None,
        checker_upstream=checker_upstream,
    )


def select_initial_checker_with_diversity(  # noqa: PLR0913
    initial_checker: str,
    drafter_report: Mapping[str, Any],
    state: dict[str, Any],
    ctx: Mapping[str, Any],
    *,
    overrides_fn: Callable[[str, str, Mapping[str, Any]], dict[str, Any]],
    next_candidate_fn: Callable[
        [str, dict[str, Any], Mapping[str, Any]], tuple[str, dict[str, Any]] | None
    ],
) -> tuple[str, list[str]]:
    """Verify Drafter/Checker diversity before invoking checker; reroute once when unpinned."""

    def _hits(slot: str) -> list[str]:
        c_ovr = overrides_fn(slot, "mismatch_checker", ctx) if slot else {}
        return evaluate_loop_pair_diversity(
            drafter_report,
            slot,
            ctx["loaded_models"],
            checker_upstream=str(c_ovr.get("upstream_model") or "") or None,
            allow_same_family=bool(ctx.get("allow_same_family", False)),
        )

    hits = _hits(initial_checker)
    if ctx["checker_slot_id"] is not None or (
        not hits and initial_checker not in state["failed_slots"]
    ):
        return initial_checker, hits
    refreshed = next_candidate_fn("mismatch_checker", state, ctx)
    if refreshed is None:
        return initial_checker, hits
    selected_checker, state["routing"]["checker"] = refreshed
    return selected_checker, _hits(selected_checker)
