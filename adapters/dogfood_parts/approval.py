"""Cross-model multi-reviewer diff review finalization for the dogfood builder loop."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.budget_state import attach_dogfood_budget, budget_halt_summary
from adapters.dogfood_parts.external_workspace import (
    _supports_keyword,
    merge_supported_checker_kwargs,
)
from adapters.dogfood_parts.external_workspace import (
    build_dogfood_result as _build_result,
)
from adapters.dogfood_parts.patcher import rollback_workspace_snapshot
from adapters.model_check import run_drafter_checker_gate_loop
from adapters.model_check_parts.feedback_routing import resolve_feedback_for_run
from adapters.model_check_parts.reviewer_routing import (
    aggregate_reviewer_verdicts,
    model_provider_identity,
    resolve_reviewer_policy,
    select_cross_provider_reviewers,
)
from adapters.model_check_parts.routing_signals import load_live_quota_state

CheckerLoopRunner = Callable[..., Mapping[str, Any]]


def _resolve_checker_outcome(
    agreement: str, changed: list[str], diff_text: str, snapshot: Any, *, dry_run: bool
) -> tuple[str, str, bool, list[str], str]:
    """Map checker agreement and dry-run flag into status, message, rollback, files, and diff."""
    if agreement == "agreed":
        if dry_run:
            rollback_workspace_snapshot(snapshot)
        tail = " and rolled back" if dry_run else ""
        lead = "Dry-run patch" if dry_run else "Patch"
        msg = f"{lead} verified ({len(changed)} file(s)){tail}; awaiting explicit human approval."
        return "ready_for_approval", msg, dry_run, changed, diff_text
    rollback_workspace_snapshot(snapshot)
    if agreement == "disagreement_flagged":
        msg = (
            "Deterministic checks passed; diff review requested changes and rolled back "
            "the workspace for human review."
        )
        return "disagreement_flagged", msg, True, [], diff_text
    msg = "Cross-model diff review blocked the candidate patch; workspace rolled back."
    return "blocked", msg, True, [], ""


def _last_drafter_slot(attempts: Sequence[Mapping[str, Any]], model_cfg: Mapping[str, Any]) -> str:
    for entry in reversed(attempts):
        if isinstance(entry, Mapping):
            slot = str(entry.get("drafter_slot_id") or "").strip()
            if slot:
                return slot
    return str(model_cfg.get("drafter_slot_id") or "").strip()


def _provider_map(models_catalog: Any, capabilities: Any) -> dict[str, str]:
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (list(models_catalog) if isinstance(models_catalog, Sequence) else [])
    )
    cap_map = (
        {
            str(c["model_id"]).strip(): c
            for c in capabilities.get("model_capabilities", [])
            if isinstance(c, Mapping) and str(c.get("model_id") or "").strip()
        }
        if isinstance(capabilities, Mapping)
        else None
    )
    return {
        str(m["model_id"]).strip(): model_provider_identity(m, cap_map)
        for m in raw
        if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()
    }


def _select_review_panel(
    state: Mapping[str, Any], cfg: Mapping[str, Any], runner: CheckerLoopRunner
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, str]]:
    """Resolve harness stakes policy and cross-provider reviewers from catalogs and live signals."""
    anchored = cfg.get("anchored_catalogs", {})
    model_cfg = cfg.get("model_cfg", {})
    h_path = anchored.get("harnesses_catalog_path")
    policy = resolve_reviewer_policy(
        str(cfg.get("harness_id") or "dev"),
        stakes=cfg.get("stakes"),
        harnesses_catalog_path=h_path if isinstance(h_path, Path) else None,
    )
    models = model_cfg.get("models_catalog") or anchored.get("models_catalog")
    caps = model_cfg.get("model_capabilities") or anchored.get("model_capabilities")
    prov_map = _provider_map(models, caps)
    if models is None or not _supports_keyword(runner, "checker_slot_id"):
        return policy, [], prov_map
    drafter_id = _last_drafter_slot(state.get("attempts", ()), model_cfg)
    explicit_checker = str(model_cfg.get("checker_slot_id") or "").strip() or None
    feedback = resolve_feedback_for_run(
        routing_feedback=model_cfg.get("routing_feedback"),
        routing_feedback_path=model_cfg.get("routing_feedback_path"),
        auto_probe=bool(model_cfg.get("auto_probe", False)),
        drafter_slot_id=drafter_id or None,
        checker_slot_id=explicit_checker,
    )
    reviewers = select_cross_provider_reviewers(
        drafter_slot_id=drafter_id,
        models_catalog=models,
        model_capabilities=caps,
        onboarding_profiles=model_cfg.get("onboarding_profiles")
        or anchored.get("onboarding_profiles"),
        feedback=feedback,
        quota_state=load_live_quota_state(),
        usage_snapshot=model_cfg.get("usage_snapshot"),
        count=int(policy["reviewer_count"]),
        require_distinct_provider=bool(policy["require_distinct_provider"]),
        require_distinct_pool=bool(policy["require_distinct_pool"]),
        explicit_checker_slot_id=explicit_checker,
    )
    return policy, reviewers, prov_map


def _reviewer_outcome_from_gate(
    gate: Mapping[str, Any],
    fallback_slot: str,
    prov_map: Mapping[str, str],
) -> dict[str, Any]:
    checker = gate.get("mismatch_checker")
    routing = gate.get("routing")
    r_chk = routing.get("checker") if isinstance(routing, Mapping) else {}
    slot_id = (
        (str(checker.get("model_id") or "").strip() if isinstance(checker, Mapping) else "")
        or (str(r_chk.get("model_id") or "").strip() if isinstance(r_chk, Mapping) else "")
        or fallback_slot
        or "checker"
    )
    provider = (
        str(checker.get("provider") or "").strip() if isinstance(checker, Mapping) else ""
    ) or prov_map.get(slot_id, "unknown")
    agreement = str(gate.get("agreement_status") or "blocked").strip().lower()
    verdict = (
        "approved"
        if agreement == "agreed"
        else ("changes_requested" if agreement == "disagreement_flagged" else "blocked")
    )
    return {
        "slot_id": slot_id,
        "provider": provider or "unknown",
        "verdict": verdict,
        "summary": str(gate.get("agreement_summary") or "").strip(),
    }


def _invoke_review_panel(  # noqa: PLR0913
    runner: CheckerLoopRunner,
    prompt: str,
    diff_input: str,
    base_kwargs: dict[str, Any],
    *,
    panel: Sequence[Mapping[str, Any]],
    prov_map: Mapping[str, str],
    tracker: Any,
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Run one or more cross-provider reviewers and return primary gate + reviewer outcomes."""
    targets = list(panel) if panel else [{}]
    primary_gate: dict[str, Any] = {}
    outcomes: list[dict[str, Any]] = []
    for index, rev in enumerate(targets):
        if tracker is not None and (tracker.halted or not tracker.check_before_call().allowed):
            return primary_gate, outcomes, True
        call_kw = dict(base_kwargs)
        rev_slot = str(rev.get("slot_id") or "").strip()
        if rev_slot and _supports_keyword(runner, "checker_slot_id"):
            call_kw["checker_slot_id"] = rev_slot
        gate = dict(runner(prompt, diff_input, **call_kw))
        if index == 0:
            primary_gate = gate
        outcomes.append(_reviewer_outcome_from_gate(gate, rev_slot, prov_map))
        if tracker is not None and tracker.halted:
            return primary_gate, outcomes, True
    return primary_gate, outcomes, False


def _build_participants(  # noqa: PLR0913
    state: Mapping[str, Any],
    cfg: Mapping[str, Any],
    primary_gate: Mapping[str, Any],
    *,
    agg: Mapping[str, Any],
    prov_map: Mapping[str, str],
    stakes: str,
) -> dict[str, Any]:
    drafter_slot = _last_drafter_slot(state.get("attempts", ()), cfg.get("model_cfg", {}))
    if not drafter_slot and isinstance(primary_gate.get("drafter"), Mapping):
        drafter_slot = str(primary_gate["drafter"].get("model_id") or "").strip()
    drafter_prov = prov_map.get(drafter_slot, "unknown") if drafter_slot else "custom"
    return {
        "drafter": {"slot_id": drafter_slot or "custom_callback", "provider": drafter_prov},
        "reviewers": list(agg.get("reviewers") or ()),
        "stakes": stakes,
        "disagreement_detected": bool(agg.get("disagreement_detected")),
    }


def finalize_dogfood_review(state: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Delegate cross-model diff verification across the stakes-based reviewer panel."""
    runner: CheckerLoopRunner = cfg["checker_loop_runner"] or run_drafter_checker_gate_loop
    changed, diff_text = list(state["changed_files"]), str(state["diff_summary"])
    verif = state["last_verification"]
    shared = {
        "verification": verif,
        "dry_run": bool(cfg["dry_run"]),
        "external_workspace": bool(cfg.get("external_workspace", False)),
    }
    max_attempts, tracker = cfg["max_attempts"], cfg.get("budget_tracker")
    if tracker is not None and not tracker.check_before_call().allowed:
        rollback_workspace_snapshot(state.get("snapshot"))
        return attach_dogfood_budget(
            _build_result(
                "halted",
                budget_halt_summary(tracker),
                state["attempts"],
                max_attempts,
                rolled_back=True,
                **shared,
            ),
            tracker,
        )
    policy, panel, prov_map = _select_review_panel(state, cfg, runner)
    diff_input = (
        f"Goal:\n{str(cfg['task_prompt']).strip()}\n\nChanged files:\n{', '.join(changed)}\n\n"
        f"Verification:\n{verif.get('summary', '')}\n\nUnified diff:\n{diff_text}"
    )
    extra_call: dict[str, Any] = {
        "harness_id": cfg["harness_id"],
        "step_name": "dogfood_diff_review",
        "checker_prompt": "Inspect diff and verification summary for mismatches or issues.",
        **cfg["model_cfg"],
    }
    if tracker is not None and _supports_keyword(runner, "budget_tracker"):
        extra_call["budget_tracker"] = tracker
    call_kwargs = merge_supported_checker_kwargs(
        runner, extra_call, cfg.get("anchored_catalogs", {})
    )
    try:
        prompt = "Review the verified workspace diff against the atomic slice goal for alignment."
        gate, reviewer_outcomes, halted = _invoke_review_panel(
            runner, prompt, diff_input, call_kwargs, panel=panel, prov_map=prov_map, tracker=tracker
        )
    except Exception as exc:
        rollback_workspace_snapshot(state.get("snapshot"))
        detail = f"{type(exc).__name__}: {exc}" if str(exc).strip() else type(exc).__name__
        msg = f"Cross-model diff review halted ({detail}); workspace rolled back cleanly."
        return _build_result(
            "blocked", msg, state["attempts"], max_attempts, rolled_back=True, **shared
        )
    agg = aggregate_reviewer_verdicts(reviewer_outcomes)
    participants = _build_participants(
        state, cfg, gate, agg=agg, prov_map=prov_map, stakes=str(policy.get("stakes") or "low")
    )
    g_map, routing, metrics = gate.get("gates"), gate.get("routing"), gate.get("metrics")
    verdict: dict[str, Any] = {
        "status": str(gate.get("status", "blocked")),
        "agreement_status": agg["agreement_status"]
        if len(reviewer_outcomes) > 1
        else str(gate.get("agreement_status", "blocked")),
        "agreement_summary": agg["summary"]
        if len(reviewer_outcomes) > 1
        else str(gate.get("agreement_summary", "")),
        "gates_passed": isinstance(g_map, Mapping) and bool(g_map.get("passed", False)),
        "routing": dict(routing) if isinstance(routing, Mapping) else {},
        "metrics": dict(metrics) if isinstance(metrics, Mapping) else {},
        "reviewers": list(agg["reviewers"]),
        "disagreement_detected": bool(agg["disagreement_detected"]),
        "rl_trajectory_record": gate.get("rl_trajectory_record"),
    }
    if tracker is not None and (halted or tracker.halted):
        rollback_workspace_snapshot(state.get("snapshot"))
        return attach_dogfood_budget(
            _build_result(
                "halted",
                budget_halt_summary(tracker),
                state["attempts"],
                max_attempts,
                checker_verdict=verdict,
                participants=participants,
                rolled_back=True,
                **shared,
            ),
            tracker,
        )
    status, msg, rolled, out_files, out_diff = _resolve_checker_outcome(
        verdict["agreement_status"],
        changed,
        diff_text,
        state.get("snapshot"),
        dry_run=shared["dry_run"],
    )
    return attach_dogfood_budget(
        _build_result(
            status,
            msg,
            state["attempts"],
            max_attempts,
            changed_files=out_files,
            checker_verdict=verdict,
            participants=participants,
            rolled_back=rolled,
            diff_preview=out_diff,
            **shared,
        ),
        tracker,
    )


__all__ = ["finalize_dogfood_review"]
