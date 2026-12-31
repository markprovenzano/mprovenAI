"""Cross-provider panel diversity, skill-lift binding helpers, and scoreboard table rendering."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.eval_parts.exploration_cli import load_reliable_catch_floor
from adapters.eval_parts.skill_lift_flips import format_top_case_regressions_line
from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.model_check_parts.reviewer_routing import (
    model_provider_identity,
    resolve_reviewer_policy,
)

RELIABLE_CATCH_FLOOR = load_reliable_catch_floor()
MAX_ACCEPTABLE_FP_RATE = 0.25


def _extract_models_by_id(models_catalog: Any) -> dict[str, Mapping[str, Any]]:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return {}
    return {
        str(entry["model_id"]).strip(): entry
        for entry in raw
        if isinstance(entry, Mapping) and str(entry.get("model_id") or "").strip()
    }


def select_cross_provider_panel(
    candidate_slot_ids: Sequence[str],
    models_catalog: Any,
    *,
    target_depth: int,
    require_distinct_provider: bool = True,
) -> list[dict[str, str]]:
    """Select up to ``target_depth`` slots preferring distinct providers ahead of repeats."""
    by_id = _extract_models_by_id(models_catalog)
    ordered = [str(s).strip() for s in candidate_slot_ids if str(s).strip()]
    picked: list[dict[str, str]] = []
    used_slots: set[str] = set()
    used_provs: set[str] = set()
    passes = (True, False) if require_distinct_provider else (False,)
    for distinct_only in passes:
        for sid in ordered:
            if len(picked) >= target_depth:
                return picked
            if sid in used_slots:
                continue
            entry = by_id.get(sid, {"model_id": sid})
            raw_prov = model_provider_identity(entry)
            prov = (
                canonical_provider_key(
                    raw_prov,
                    slot_id=sid,
                    endpoint_url=str(entry.get("endpoint_url") or "") or None,
                )
                or raw_prov
            )
            if distinct_only and prov != "unknown" and prov in used_provs:
                continue
            picked.append({"slot_id": sid, "provider": prov})
            used_slots.add(sid)
            if prov != "unknown":
                used_provs.add(prov)
    return picked


def compute_panel_provider_diversity(
    slot_ids: Sequence[str],
    models_catalog: Any,
    *,
    harness_id: str = "dev",
    stakes: str = "high",
    harnesses_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute cross-provider panel diversity using catalog ``stakes_depth`` policy."""
    policy = resolve_reviewer_policy(harness_id, stakes=stakes, harnesses_catalog=harnesses_catalog)
    target_depth = max(1, int(policy.get("reviewer_count") or 1))
    require_distinct = bool(policy.get("require_distinct_provider", True))
    panel = select_cross_provider_panel(
        slot_ids,
        models_catalog,
        target_depth=target_depth,
        require_distinct_provider=require_distinct,
    )
    providers = sorted({row["provider"] for row in panel if row["provider"]})
    panel_size = len(panel)
    distinct = len(providers)
    ratio = round(distinct / panel_size, 4) if panel_size > 0 else 0.0
    return {
        "distinct_providers": distinct,
        "panel_size": panel_size,
        "diversity_ratio": ratio,
        "target_depth": target_depth,
        "stakes": str(policy.get("stakes") or stakes),
        "providers": providers,
        "cross_provider_satisfied": panel_size >= target_depth and distinct >= target_depth,
    }


def _net_balanced_rate(rates: Mapping[str, Any] | None) -> float:
    if rates is None:
        return 0.0
    return float(rates.get("defect_catch_rate") or 0.0) - float(
        rates.get("false_positive_rate") or 0.0
    )


def _classify_skill_binding(
    slot_id: str,
    pair_stats: Mapping[str, Any],
    assisted_skills: Sequence[str],
    delta: float,
) -> tuple[str, str]:
    matched_count = int(pair_stats["matched_pair_count"])
    base_m = pair_stats["matched_base_rates"] or pair_stats["all_base_rates"]
    assist_m = pair_stats["matched_assist_rates"] or pair_stats["all_assist_rates"]
    base_catch = float((base_m or {}).get("defect_catch_rate") or 0.0)
    base_fp = float((base_m or {}).get("false_positive_rate") or 0.0)
    assist_catch = float((assist_m or {}).get("defect_catch_rate") or 0.0)
    assist_fp = float((assist_m or {}).get("false_positive_rate") or 0.0)
    if (
        base_m is not None
        and base_catch >= RELIABLE_CATCH_FLOOR
        and base_fp <= MAX_ACCEPTABLE_FP_RATE
    ):
        return (
            "reliable_baseline",
            f"{slot_id} catches {base_catch:.0%} of poisoned defects at baseline "
            f"(FP {base_fp:.0%}).",
        )
    if matched_count == 0:
        inc = float(pair_stats["incomplete_pair_rate"])
        return (
            "incomplete_pairs",
            f"{slot_id} completed zero matched baseline/skill_assisted pairs "
            f"(incomplete_pair_rate={inc:.0%}).",
        )
    if assist_fp > MAX_ACCEPTABLE_FP_RATE:
        return (
            "needs_skill_calibration",
            f"{slot_id} over-rejected clean canaries with skills "
            f"(FP {assist_fp:.0%} > {MAX_ACCEPTABLE_FP_RATE:.0%}; net lift {delta:+.0%}).",
        )
    if assist_catch >= RELIABLE_CATCH_FLOOR and delta > 0.0:
        return (
            "recommended_with_skills",
            f"{slot_id} improves balanced defect catch by {delta:+.0%} to {assist_catch:.0%} "
            f"(FP {assist_fp:.0%}) with {', '.join(assisted_skills)}.",
        )
    return (
        "needs_skill_calibration",
        f"{slot_id} recorded {assist_catch:.0%} catch (FP {assist_fp:.0%}, lift {delta:+.0%}); "
        "expand checklist/skill intervention before demoting.",
    )


def build_skill_binding_rec(
    slot_id: str,
    role_id: str,
    pair_stats: Mapping[str, Any],
    assisted_skills: Sequence[str],
) -> dict[str, Any]:
    """Build one matched-pair skill-binding recommendation penalizing clean false positives."""
    mb = pair_stats["matched_base_rates"]
    ma = pair_stats["matched_assist_rates"]
    delta = (
        round(max(-1.0, min(1.0, _net_balanced_rate(ma) - _net_balanced_rate(mb))), 4)
        if mb is not None and ma is not None
        else 0.0
    )
    status, rationale = _classify_skill_binding(slot_id, pair_stats, assisted_skills, delta)
    disp_b = mb or pair_stats["all_base_rates"]
    disp_a = ma or pair_stats["all_assist_rates"]
    return {
        "slot_id": slot_id,
        "role_id": role_id,
        "recommended_skill_ids": list(assisted_skills)
        if status == "recommended_with_skills"
        else [],
        "binding_status": status,
        "matched_pair_count": int(pair_stats["matched_pair_count"]),
        "total_pair_count": int(pair_stats["total_pair_count"]),
        "incomplete_pair_rate": float(pair_stats["incomplete_pair_rate"]),
        "baseline_defect_catch_rate": disp_b["defect_catch_rate"] if disp_b else None,
        "baseline_false_positive_rate": disp_b["false_positive_rate"] if disp_b else None,
        "baseline_balanced_score": disp_b["balanced_score"] if disp_b else None,
        "skill_assisted_defect_catch_rate": disp_a["defect_catch_rate"] if disp_a else None,
        "skill_assisted_false_positive_rate": disp_a["false_positive_rate"] if disp_a else None,
        "skill_assisted_balanced_score": disp_a["balanced_score"] if disp_a else None,
        "skill_lift_delta": delta,
        "latency_delta_ms": pair_stats["latency_delta_ms"],
        "token_delta": pair_stats["token_delta"],
        "rationale": rationale,
    }


def _fmt_signed(value: Any, suffix: str = "") -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return "-"
    return f"{int(round(value)):+d}{suffix}"


def _fmt_pct(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return "-"
    return f"{float(value):.0%}"


def _format_binding_row(binding: Mapping[str, Any], width: int) -> str:
    sid = str(binding.get("slot_id") or "")
    matched = int(binding.get("matched_pair_count") or 0)
    total = int(binding.get("total_pair_count") or matched)
    fp_val = (
        binding.get("skill_assisted_false_positive_rate")
        if binding.get("skill_assisted_false_positive_rate") is not None
        else binding.get("baseline_false_positive_rate")
    )
    bal_val = (
        binding.get("skill_assisted_balanced_score")
        if binding.get("skill_assisted_balanced_score") is not None
        else binding.get("baseline_balanced_score")
    )
    pairs = f"{matched}/{total}"
    inc = _fmt_pct(binding.get("incomplete_pair_rate", 0.0))
    base_c = _fmt_pct(binding.get("baseline_defect_catch_rate"))
    skill_c = _fmt_pct(binding.get("skill_assisted_defect_catch_rate"))
    lift_v = float(binding.get("skill_lift_delta") or 0.0)
    lat_d = _fmt_signed(binding.get("latency_delta_ms"), "ms")
    tok_d = _fmt_signed(binding.get("token_delta"))
    status = binding.get("binding_status", "unknown")
    return (
        f"{sid:<{width}}  {pairs:>5}  {inc:>4}  {base_c:>5}  {skill_c:>5}  "
        f"{lift_v:>+6.0%}  {_fmt_pct(fp_val):>4}  {_fmt_pct(bal_val):>5}  "
        f"{lat_d:>7}  {tok_d:>6}  {status}"
    )


def _format_diversity_line(lift: Mapping[str, Any]) -> str | None:
    div = lift.get("panel_provider_diversity")
    if not isinstance(div, Mapping) or int(div.get("panel_size") or 0) <= 0:
        return None
    provs = ", ".join(str(p) for p in (div.get("providers") or ())) or "none"
    return (
        f"Panel provider diversity (stakes={div.get('stakes', 'high')} "
        f"depth={div.get('target_depth', 1)}): "
        f"{div.get('distinct_providers', 0)}/{div.get('panel_size', 0)} distinct "
        f"({float(div.get('diversity_ratio') or 0.0):.0%}, providers: {provs})"
    )


def format_skill_lift_table_lines(summary: Mapping[str, Any]) -> list[str]:
    """Render a compact terminal Skill-Lift table when reviewer canary telemetry is present."""
    lift = summary.get("skill_lift_telemetry")
    bindings = lift.get("recommended_skill_bindings") if isinstance(lift, Mapping) else None
    if not isinstance(bindings, Sequence) or isinstance(bindings, str | bytes):
        return []
    rows = [b for b in bindings if isinstance(b, Mapping)]
    if not rows:
        return []
    width = max(len("Slot"), *(len(str(b.get("slot_id") or "")) for b in rows))
    header = (
        f"{'Slot':<{width}}  {'Pairs':>5}  {'Inc':>4}  {'Base':>5}  {'Skill':>5}  "
        f"{'Lift':>6}  {'FP':>4}  {'Bal':>5}  {'LatD':>7}  {'TokD':>6}  Status"
    )
    lines = [
        "Skill-Lift:",
        header,
        "-" * len(header),
        *(_format_binding_row(b, width) for b in rows),
    ]
    if isinstance(lift, Mapping) and (
        reg_line := format_top_case_regressions_line(lift.get("case_regression_summary"))
    ):
        lines.append(reg_line)
    if isinstance(lift, Mapping) and (div_line := _format_diversity_line(lift)):
        lines.append(div_line)
    return lines


def compute_matched_pair_deltas(
    matched_keys: Sequence[str],
    base_idx: Mapping[str, Mapping[str, Any]],
    assist_idx: Mapping[str, Mapping[str, Any]],
) -> tuple[int | None, int | None]:
    """Return rounded mean signed ``(latency_delta_ms, token_delta)`` across matched pairs."""
    if not matched_keys:
        return None, None
    lat_diffs = [
        int(assist_idx[k].get("latency_ms") or 0) - int(base_idx[k].get("latency_ms") or 0)
        for k in matched_keys
    ]
    tok_diffs = [
        (int(assist_idx[k].get("input_tokens") or 0) + int(assist_idx[k].get("output_tokens") or 0))
        - (int(base_idx[k].get("input_tokens") or 0) + int(base_idx[k].get("output_tokens") or 0))
        for k in matched_keys
    ]
    return int(round(sum(lat_diffs) / len(lat_diffs))), int(round(sum(tok_diffs) / len(tok_diffs)))


def canary_taxonomy(
    *, rubber_stamped: bool, false_positive: bool, observed: str, bare_rejected: bool
) -> list[str]:
    """Return normalized canary defect taxonomy tags for one graded response."""
    tags = (
        ["rubber_stamp_approval"]
        if rubber_stamped
        else (
            ["false_positive_rejection"]
            if false_positive
            else (["verdict_unparsed"] if observed == "unparsed" else [])
        )
    )
    return [*tags, "bare_approval_rejected"] if bare_rejected else tags


def balanced_canary_score(recall: float, fp_rate: float, poisoned_n: int, clean_n: int) -> float:
    """Compute balanced precision/specificity canary score."""
    spec = 1.0 - fp_rate
    if poisoned_n and clean_n:
        return round((recall + spec) / 2.0, 4)
    return round(recall if poisoned_n else (spec if clean_n else 0.0), 4)


__all__ = [
    "MAX_ACCEPTABLE_FP_RATE",
    "RELIABLE_CATCH_FLOOR",
    "balanced_canary_score",
    "build_skill_binding_rec",
    "canary_taxonomy",
    "compute_matched_pair_deltas",
    "compute_panel_provider_diversity",
    "format_skill_lift_table_lines",
    "select_cross_provider_panel",
]
