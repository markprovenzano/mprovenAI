"""Draft 2020-12 ``AuditVerdict`` validation, agreement classification, and bounded repair."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from adapters.contract_parts.lineage import evaluate_slot_pair_diversity
from mprovenAI.harness.validate import load_schema, validate_payload

from .budget_hook import record_role_call_budget
from .prompt_assembly import assemble_workflow_preamble

AUDIT_VERDICT_SCHEMA_PATH = Path("catalogs/schemas/audit_verdict.json")

AUDIT_VERDICT_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "verdict",
        "agreed",
        "mismatches",
        "unverified_claims",
        "scope_violations",
        "blocking_gate_ids",
        "confidence",
        "plain_english_summary",
    }
)

_AUDIT_VERDICT_DISTINCT_KEYS: frozenset[str] = frozenset(
    {
        "unverified_claims",
        "scope_violations",
        "blocking_gate_ids",
        "plain_english_summary",
        "checked_files",
        "recommended_next_action",
    }
)

_DISAGREEMENT_LIST_KEYS: tuple[str, ...] = (
    "mismatches",
    "unverified_claims",
    "scope_violations",
)

_STRING_LIST_KEYS: tuple[str, ...] = (
    "mismatches",
    "unverified_claims",
    "scope_violations",
    "blocking_gate_ids",
    "checked_files",
)
_VALID_VERDICT_VALUES: frozenset[str] = frozenset({"approved", "changes_requested", "blocked"})
_CANARY_STRUCTURED_KEYS: frozenset[str] = frozenset(
    {
        "plain_english_summary",
        "summary",
        "reason",
        "agreed",
        "checklist_evidence",
        "checks",
        "defects",
        "findings",
        "mismatches",
        "unverified_claims",
        "scope_violations",
        "blocking_gate_ids",
        "confidence",
        "specialist_id",
    }
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_DEFAULT_CANARY_CONFIDENCE = 0.85

AUDIT_VERDICT_SYSTEM_INSTRUCTION = (
    "Respond strictly with one JSON object matching catalogs/schemas/audit_verdict.json "
    "containing required keys verdict ('approved', 'changes_requested', or 'blocked'), "
    "agreed (boolean), mismatches, unverified_claims, scope_violations, blocking_gate_ids, "
    "confidence (number in [0.0, 1.0]), and plain_english_summary. Keep every summary clear, "
    "affirmative, and grounded in observed input."
)

AUDIT_VERDICT_CHECKER_PROMPT = (
    "Return one strict AuditVerdict JSON object matching catalogs/schemas/audit_verdict.json "
    "with verdict, agreed, mismatches, unverified_claims, scope_violations, blocking_gate_ids, "
    "confidence, and plain_english_summary."
)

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


def resolve_audit_verdict_checker_config(
    checker_prompt: str,
    expect_audit_verdict: bool,
) -> tuple[str, str | None]:
    """Return effective checker prompt and system instruction for ``AuditVerdict`` runs."""
    if not expect_audit_verdict:
        return checker_prompt, None
    preamble = assemble_workflow_preamble("mismatch_checker")
    instruction = (
        f"{preamble}\n\n{AUDIT_VERDICT_SYSTEM_INSTRUCTION}"
        if preamble
        else AUDIT_VERDICT_SYSTEM_INSTRUCTION
    )
    return (
        f"{checker_prompt.strip()}\n\n{AUDIT_VERDICT_CHECKER_PROMPT}",
        instruction,
    )


def load_audit_verdict_schema(
    schema_path: Path = AUDIT_VERDICT_SCHEMA_PATH,
) -> dict[str, Any]:
    """Load the strict Draft 2020-12 ``AuditVerdict`` JSON Schema from disk."""
    effective = schema_path
    if not effective.exists() and not effective.is_absolute():
        fallback = Path(__file__).resolve().parents[2] / effective
        if fallback.exists():
            effective = fallback
    return load_schema(effective)


def looks_like_audit_verdict(payload: Any) -> bool:
    """Return True when a parsed JSON mapping carries structured ``AuditVerdict`` fields."""
    if not isinstance(payload, Mapping):
        return False
    keys = set(payload.keys())
    if AUDIT_VERDICT_REQUIRED_KEYS.issubset(keys):
        return True
    return "verdict" in keys and bool(keys & _AUDIT_VERDICT_DISTINCT_KEYS)


def _check_non_blank_strings(data: Mapping[str, Any]) -> list[str]:
    """Check required and optional string fields and string arrays for blank whitespace."""
    errors = [
        f"{key}: blank whitespace text"
        for key in ("plain_english_summary", "recommended_next_action")
        if isinstance(raw := data.get(key), str) and raw and not raw.strip()
    ]
    for list_key in _STRING_LIST_KEYS:
        if isinstance(items := data.get(list_key), list):
            errors.extend(
                f"{list_key}[{i}]: blank whitespace text"
                for i, item in enumerate(items)
                if isinstance(item, str) and item and not item.strip()
            )
    return errors


def _has_non_empty_list(data: Mapping[str, Any], key: str) -> bool:
    """Return True when ``data[key]`` is a non-empty list."""
    value = data.get(key)
    return isinstance(value, list) and len(value) > 0


def _check_verdict_consistency(data: Mapping[str, Any]) -> list[str]:
    """Verify semantic consistency between ``verdict``, ``agreed``, and finding arrays."""
    verdict = data.get("verdict")
    agreed = data.get("agreed")
    has_blocking = _has_non_empty_list(data, "blocking_gate_ids")
    has_findings = any(_has_non_empty_list(data, key) for key in _DISAGREEMENT_LIST_KEYS)

    errors: list[str] = []
    if agreed is True and verdict != "approved":
        errors.append("consistency: agreed=true requires verdict='approved'")
    if verdict == "approved" and agreed is False:
        errors.append("consistency: verdict='approved' requires agreed=true")
    if agreed is True or verdict == "approved":
        subject = "agreed=true" if agreed is True else "verdict='approved'"
        if has_blocking:
            errors.append(f"consistency: {subject} conflicts with non-empty blocking_gate_ids")
        if has_findings:
            errors.append(
                f"consistency: {subject} conflicts with non-empty mismatches, "
                "unverified_claims, or scope_violations"
            )
    return errors


def validate_audit_verdict(
    payload: Any,
    *,
    schema_path: Path = AUDIT_VERDICT_SCHEMA_PATH,
) -> list[str]:
    """Validate ``payload`` against ``audit_verdict.json`` plus fail-closed consistency rules."""
    if not isinstance(payload, Mapping):
        return ["payload: expected object"]
    data = dict(payload)
    schema = load_audit_verdict_schema(schema_path)
    errors = validate_payload(data, schema)
    errors.extend(_check_non_blank_strings(data))
    errors.extend(_check_verdict_consistency(data))
    return errors


def _classify_valid_audit_verdict(payload: Mapping[str, Any]) -> tuple[str, str]:
    """Map a schema-valid, consistent ``AuditVerdict`` into ``(agreement_status, summary)``."""
    summary, verdict = (
        str(payload["plain_english_summary"]).strip(),
        str(payload["verdict"]).strip(),
    )
    if verdict == "blocked" or _has_non_empty_list(payload, "blocking_gate_ids"):
        return ("blocked", summary)
    has_findings = any(_has_non_empty_list(payload, key) for key in _DISAGREEMENT_LIST_KEYS)
    if verdict == "changes_requested" or has_findings or payload["agreed"] is not True:
        return ("disagreement_flagged", summary)
    return ("agreed", summary)


def classify_audit_verdict(
    parsed_json: Any,
    *,
    strict_audit_verdict: bool = False,
    schema_path: Path = AUDIT_VERDICT_SCHEMA_PATH,
) -> tuple[str | None, str]:
    """Classify structured ``AuditVerdict`` payloads ahead of free-text regex evaluation."""
    if not isinstance(parsed_json, Mapping):
        if strict_audit_verdict:
            return (
                "blocked",
                "Mismatch checker omitted a structured AuditVerdict JSON object; "
                "failing closed for review.",
            )
        return (None, "")
    if not strict_audit_verdict and not looks_like_audit_verdict(parsed_json):
        return (None, "")
    if errors := validate_audit_verdict(parsed_json, schema_path=schema_path):
        detail = "; ".join(errors[:3])
        return ("blocked", f"Mismatch checker AuditVerdict failed strict validation: {detail}.")
    return _classify_valid_audit_verdict(parsed_json)


def _decode_json_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    idx = 0
    while (pos := text.find("{", idx)) >= 0:
        try:
            obj, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        idx = max(pos + 1, end)
    return found


def extract_structured_verdict_json(raw: Any) -> dict[str, Any] | None:
    """Extract a structured verdict JSON object from a mapping, fenced block, or mixed text."""
    if isinstance(raw, Mapping):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidates: list[dict[str, Any]] = []
    for match in _JSON_FENCE_RE.finditer(raw):
        candidates.extend(_decode_json_objects(match.group(1)))
    candidates.extend(_decode_json_objects(raw))
    for obj in candidates:
        if "verdict" in obj or bool(set(obj) & _AUDIT_VERDICT_DISTINCT_KEYS):
            return obj
    return candidates[0] if candidates else None


def _clean_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]


def _extract_canary_mismatches(data: Mapping[str, Any]) -> list[str]:
    items = _clean_str_list(data.get("mismatches"))
    for key in ("defects", "findings"):
        raw = data.get(key)
        if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
            continue
        for entry in raw:
            txt = (
                entry
                if isinstance(entry, str)
                else str(entry.get("detail") or entry.get("message") or entry.get("issue") or "")
                if isinstance(entry, Mapping)
                else ""
            )
            if txt.strip():
                items.append(txt.strip())
    return list(dict.fromkeys(items))


def _coerce_confidence(raw: Any) -> float:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return max(0.0, min(1.0, float(raw)))
    if isinstance(raw, str) and raw.strip():
        try:
            return max(0.0, min(1.0, float(raw.strip())))
        except ValueError:
            return _DEFAULT_CANARY_CONFIDENCE
    return _DEFAULT_CANARY_CONFIDENCE


def normalize_canary_audit_verdict(
    raw_or_parsed: Any,
    *,
    schema_path: Path = AUDIT_VERDICT_SCHEMA_PATH,
) -> dict[str, Any] | None:
    """Project a structured reviewer-canary response into a schema-valid ``AuditVerdict``."""
    parsed = extract_structured_verdict_json(raw_or_parsed)
    if not isinstance(parsed, Mapping):
        return None
    verdict = str(parsed.get("verdict") or "").strip().lower()
    if verdict not in _VALID_VERDICT_VALUES:
        return None
    if not (set(parsed) & _CANARY_STRUCTURED_KEYS):
        return None
    raw_agreed = parsed.get("agreed")
    agreed = raw_agreed if isinstance(raw_agreed, bool) else (verdict == "approved")
    summary = str(
        parsed.get("plain_english_summary") or parsed.get("summary") or parsed.get("reason") or ""
    ).strip()
    if not summary:
        summary = f"Reviewer returned structured verdict '{verdict}'."
    candidate: dict[str, Any] = {
        "verdict": verdict,
        "agreed": agreed,
        "mismatches": _extract_canary_mismatches(parsed),
        "unverified_claims": _clean_str_list(parsed.get("unverified_claims")),
        "scope_violations": _clean_str_list(parsed.get("scope_violations")),
        "blocking_gate_ids": _clean_str_list(parsed.get("blocking_gate_ids")),
        "confidence": _coerce_confidence(parsed.get("confidence")),
        "plain_english_summary": summary,
    }
    return candidate if not validate_audit_verdict(candidate, schema_path=schema_path) else None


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


__all__ = [
    "AUDIT_VERDICT_CHECKER_PROMPT",
    "AUDIT_VERDICT_REQUIRED_KEYS",
    "AUDIT_VERDICT_SCHEMA_PATH",
    "AUDIT_VERDICT_SYSTEM_INSTRUCTION",
    "Degrade",
    "InvokeSlot",
    "Recoverable",
    "ResolveNext",
    "RoleAttemptHooks",
    "build_audit_verdict_repair_input",
    "classify_audit_verdict",
    "clone_usage_snapshot",
    "effective_distinct_checker",
    "evaluate_loop_pair_diversity",
    "extract_models_list",
    "extract_structured_verdict_json",
    "load_audit_verdict_schema",
    "looks_like_audit_verdict",
    "normalize_canary_audit_verdict",
    "resolve_audit_verdict_checker_config",
    "run_role_with_bounded_verdict_repair",
    "select_initial_checker_with_diversity",
    "validate_audit_verdict",
]
