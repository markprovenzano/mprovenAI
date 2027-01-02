"""Auto-probe secret-backend handoff and reactive runtime failover for ``--gate-loop``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters import onboarding as _onboarding_mod
from adapters.contract_parts.lineage import loaded_models_from_runtimes
from adapters.contracts import parse_secret_ref

from .namespace import live_model_check
from .prompt_assembly import drafter_audit_system
from .slot_resolution import resolve_slots_with_optional_feedback
from .verdict import (
    RoleAttemptHooks,
    run_role_with_bounded_verdict_repair,
    select_initial_checker_with_diversity,
)
from .verdict import clone_usage_snapshot as _clone_usage_snapshot
from .verdict import extract_models_list as _extract_models_list

RECOVERABLE_HTTP_STATUS_CODES: frozenset[int] = frozenset({402, 404, 410, 429, 500, 502, 503, 504})
_TRANSPORT_FAILURE_IDS: frozenset[str] = frozenset(
    {
        "model_unavailable",
        "endpoint_unreachable",
        "provider_timeout",
        "rate_limit_exceeded",
        "billing_required",
    }
)
_FAST_FAIL_FAILURE_IDS: frozenset[str] = frozenset({"invalid_input"})
_PROBE_DOCTOR_KEYS: tuple[str, ...] = (
    "secrets_catalog",
    "onboarding_profiles",
    "preferred_secret_backend",
    "probe_transport",
    "secret_resolver",
    "env_getter",
    "environment",
)
_RESOLVER_CTX_KEYS: tuple[str, ...] = (
    "model_capabilities",
    "onboarding_profiles",
    "goal",
    "checker_goal",
    "allowed_model_statuses",
)
_CHECK_CTX_KEYS: tuple[str, ...] = (
    "model_capabilities",
    "onboarding_profiles",
    "secret_resolver",
    "probe_first",
    "http_transport",
    "probe_transport",
    "environment",
)


def _resolve_live_usage_snapshot(
    usage_snapshot: Mapping[str, Any] | None,
    loaded_models: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    probe_options: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, bool, dict[str, str]]:
    """Build a live ``usage_snapshot`` and discovered backend map when auto-probing is active."""
    if usage_snapshot is not None:
        return _clone_usage_snapshot(usage_snapshot), False, {}
    unpinned = probe_options["drafter_slot_id"] is None and probe_options["checker_slot_id"] is None
    if not (probe_options["auto_probe"] or (probe_options["probe_first"] and unpinned)):
        return None, False, {}
    doctor_report = _onboarding_mod.run_runtime_doctor(
        loaded_models, **{key: probe_options[key] for key in _PROBE_DOCTOR_KEYS}
    )
    if isinstance(probe_options, dict):
        probe_options["resolved_local_models"] = dict(
            doctor_report.get("resolved_local_models") or {}
        )
        probe_options["resolved_local_endpoints"] = dict(
            doctor_report.get("resolved_local_endpoints") or {}
        )
        probe_options["loaded_local_models"] = loaded_models_from_runtimes(
            doctor_report.get("local_runtimes")
        )
    snapshot = _clone_usage_snapshot(doctor_report.get("usage_snapshot"))
    diagnostics = doctor_report.get("slot_diagnostics")
    resolved_backends = {
        str(item["model_id"]).strip(): str(item["resolved_secret_backend"]).strip()
        for item in (diagnostics if isinstance(diagnostics, Sequence) else ())
        if isinstance(item, Mapping)
        and str(item.get("model_id") or "").strip()
        and str(item.get("resolved_secret_backend") or "").strip()
    }
    return snapshot, True, resolved_backends


def _apply_secret_backend_override(
    slot_id: str,
    role_overrides: Mapping[str, Any] | None,
    loaded_models: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    preferred_secret_backend: str | None,
    resolved_secret_backends: Mapping[str, str] | None = None,
) -> Mapping[str, Any] | None:
    """Resolve slot ``secret_ref`` via explicit override, ``--secret-backend``, then handoff."""
    if isinstance(role_overrides, Mapping) and str(role_overrides.get("secret_ref") or "").strip():
        return role_overrides
    explicit = preferred_secret_backend.strip() if isinstance(preferred_secret_backend, str) else ""
    discovered_map = (
        resolved_secret_backends if isinstance(resolved_secret_backends, Mapping) else {}
    )
    target_backend = explicit or str(discovered_map.get(slot_id) or "").strip()
    matched = (
        next(
            (
                e
                for e in _extract_models_list(loaded_models)
                if str(e.get("model_id", "")).strip() == slot_id
            ),
            None,
        )
        if target_backend
        else None
    )
    declared_ref = str(matched.get("secret_ref") or "").strip() if matched else ""
    if not declared_ref:
        return role_overrides
    try:
        parsed = parse_secret_ref(declared_ref)
    except ValueError:
        return role_overrides
    return {
        **(role_overrides or {}),
        "secret_ref": f"secret://{target_backend}/{parsed.scope}/{parsed.key_name}",
    }


def is_recoverable_slot_failure(report: Mapping[str, Any] | None) -> bool:
    """Return True when a failed slot report carries a recoverable status or availability error."""
    error = report.get("error") if isinstance(report, Mapping) else None
    if (
        not isinstance(report, Mapping)
        or report.get("status") == "ok"
        or not isinstance(error, Mapping)
    ):
        return False
    failure_id = str(error.get("failure_id") or "").strip()
    if failure_id in _FAST_FAIL_FAILURE_IDS:
        return False
    code = error.get("status_code")
    if isinstance(code, int) and not isinstance(code, bool) and code > 0:
        return code in RECOVERABLE_HTTP_STATUS_CODES
    return failure_id in _TRANSPORT_FAILURE_IDS


def mark_slot_degraded(
    usage_snapshot: Mapping[str, Any] | None, slot_id: str
) -> dict[str, Any] | None:
    """Return a copied ``usage_snapshot`` with ``slot_id`` marked ``degraded``."""
    updated = _clone_usage_snapshot(usage_snapshot)
    models = updated.setdefault("models", []) if updated is not None else None
    if not isinstance(models, list):
        return updated
    for entry in models:
        if isinstance(entry, dict) and str(entry.get("model_id", "")).strip() == slot_id:
            entry["health_status"] = "degraded"
            return updated
    models.append({"model_id": slot_id, "health_status": "degraded"})
    return updated


def _filter_remaining_models(
    loaded_models: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    excluded_ids: set[str],
    usage_snapshot: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any] | list[Mapping[str, Any]] | None, int]:
    entries = _extract_models_list(loaded_models)
    if not entries:
        return None, 0
    non_healthy = {
        str(item.get("model_id", "")).strip()
        for item in _extract_models_list(usage_snapshot)
        if item.get("health_status") != "healthy"
    }
    blocked = excluded_ids | non_healthy
    remaining = [
        e for e in entries if (mid := str(e.get("model_id", "")).strip()) and mid not in blocked
    ]
    if not remaining:
        return None, 0
    return ({"models": remaining} if isinstance(loaded_models, Mapping) else remaining), len(
        remaining
    )


def _resolve_next_candidate(
    role: str, state: Mapping[str, Any], ctx: Mapping[str, Any]
) -> tuple[str, dict[str, Any]] | None:
    """Resolve the next healthy candidate slot for ``role`` outside failed slots."""
    usage = state["working_usage"]
    remaining_catalog, remaining_count = _filter_remaining_models(
        ctx["loaded_models"], excluded_ids=state["failed_slots"], usage_snapshot=usage
    )
    if remaining_catalog is None:
        return None
    is_drafter = role == "drafter"
    allow_same = bool(ctx.get("allow_same_family", False))
    distinct = (
        False
        if is_drafter
        else (not allow_same or (bool(ctx["prefer_distinct_checker"]) and remaining_count > 1))
    )
    next_drafter, next_checker, summary = resolve_slots_with_optional_feedback(
        drafter_slot_id=None if is_drafter else state.get("active_drafter_id"),
        checker_slot_id=None,
        models_catalog=remaining_catalog,
        routers_catalog=ctx["loaded_routers"],
        usage_snapshot=usage,
        feedback=ctx.get("routing_feedback"),
        prefer_distinct_checker=distinct,
        resolver_kwargs={key: ctx[key] for key in _RESOLVER_CTX_KEYS},
        loaded_local_models=ctx.get("loaded_local_models"),
        allow_same_family=allow_same,
    )
    picked = (
        (next_drafter, summary["drafter"]) if is_drafter else (next_checker, summary["checker"])
    )
    return picked if picked[0] else None


def _effective_role_overrides(slot_id: str, role: str, ctx: Mapping[str, Any]) -> dict[str, Any]:
    overrides = ctx["drafter_overrides"] if role == "drafter" else ctx["checker_overrides"]
    effective = _apply_secret_backend_override(
        slot_id,
        overrides,
        ctx["loaded_models"],
        ctx["preferred_secret_backend"],
        ctx["resolved_secret_backends"],
    )
    ovr = dict(effective) if isinstance(effective, Mapping) else {}
    for key, ctx_key in (
        ("endpoint_url", "resolved_local_endpoints"),
        ("upstream_model", "resolved_local_models"),
    ):
        if not ovr.get(key) and (val := (ctx.get(ctx_key) or {}).get(slot_id)):
            ovr[key] = val
    return ovr


def _invoke_role_slot(
    slot_id: str, role: str, prompt_text: str, input_payload: str, ctx: Mapping[str, Any]
) -> dict[str, Any]:
    ovr = _effective_role_overrides(slot_id, role, ctx)
    is_drafter = role == "drafter"
    audit_system = drafter_audit_system(prompt_text) if is_drafter else None
    extra = {
        f"{k}_override": ovr[k]
        for k in ("max_output_tokens", "timeout_seconds")
        if ovr.get(k) is not None
    }
    return dict(
        live_model_check("run_model_check")(
            slot_id,
            prompt_text,
            input_payload,
            role=role,
            models_catalog=ctx["loaded_models"],
            secrets_catalog=ctx["secrets_catalog"],
            system_instruction=audit_system
            if is_drafter
            else ctx.get("checker_system_instruction"),
            expect_json=bool(
                ctx.get("expect_step_decision" if is_drafter else "expect_audit_verdict", False)
                or audit_system
            ),
            enable_fault_attribution=bool(ctx.get("enable_fault_attribution", True)),
            extra_headers=ovr.get("extra_headers"),
            user_agent=ovr.get("user_agent"),
            **extra,
            **{
                f"{k}_override": ovr.get(k)
                for k in ("endpoint_url", "upstream_model", "secret_ref")
            },
            **{key: ctx[key] for key in _CHECK_CTX_KEYS},
        )
    )


def _run_role_with_failover(
    role: str, initial_slot: str, state: dict[str, Any], ctx: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    hooks = RoleAttemptHooks(
        _invoke_role_slot, _resolve_next_candidate, is_recoverable_slot_failure, mark_slot_degraded
    )
    return run_role_with_bounded_verdict_repair(role, initial_slot, state, ctx, hooks)


def execute_drafter_and_checker_with_failover(
    initial_drafter: str,
    initial_checker: str,
    *,
    routing_summary: dict[str, Any],
    working_usage: dict[str, Any] | None,
    ctx: Mapping[str, Any],
) -> dict[str, Any]:
    """Execute drafter then mismatch-checker with automatic secret handoff and reactive failover."""
    state: dict[str, Any] = {
        "routing": routing_summary,
        "working_usage": working_usage,
        "failed_slots": set(),
        "attempted_models": [],
        "failover_occurred": False,
        "active_drafter_id": None,
        "checker_input": "",
    }
    active_drafter, drafter_report = _run_role_with_failover("drafter", initial_drafter, state, ctx)
    state["active_drafter_id"] = active_drafter
    checker_report: dict[str, Any] | None = None
    diversity_hits: list[str] = []
    if drafter_report.get("status") == "ok":
        checker_slot, diversity_hits = select_initial_checker_with_diversity(
            initial_checker,
            drafter_report,
            state,
            ctx,
            overrides_fn=_effective_role_overrides,
            next_candidate_fn=_resolve_next_candidate,
        )
        if not diversity_hits:
            hdr = (
                f"Draft output ({drafter_report['model_id']} / {drafter_report['upstream_model']}):"
            )
            state["checker_input"] = (
                f"Original prompt:\n{str(ctx['prompt']).strip()}\n\n"
                f"Original input:\n{str(ctx['input_text']).strip()}\n\n"
                f"{hdr}\n{drafter_report['output_text']}"
            )
            _, checker_report = _run_role_with_failover(
                "mismatch_checker", checker_slot, state, ctx
            )
    return {
        "drafter": drafter_report,
        "mismatch_checker": checker_report,
        "diversity_gate_hits": diversity_hits,
        "routing": state["routing"],
        "usage_snapshot": state["working_usage"],
        "attempted_models": state["attempted_models"],
        "failover_occurred": bool(state["failover_occurred"]),
    }


__all__ = [
    "RECOVERABLE_HTTP_STATUS_CODES",
    "execute_drafter_and_checker_with_failover",
    "is_recoverable_slot_failure",
    "mark_slot_degraded",
]
