"""CLI argument registration and extraction for rotating provider-discovery exploration."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

ONBOARD_PASS_RATE_FLOOR = 0.85


def add_eval_exploration_args(
    parser: Any, *, default_split: str, default_max_candidates: int
) -> None:
    """Register rotating provider-discovery exploration flags on an eval_sweep parser."""
    parser.add_argument(
        "--explore-discovered",
        action="store_true",
        help="Sample bounded rotating chat-capable unaccounted models from provider cache.",
    )
    parser.add_argument(
        "--explore-split",
        default=default_split,
        help=(
            f"Dynamic coverage-gap allocation ('auto', default: {default_split}) or manual "
            "established/explore/recovery override (for example '80/15/5')."
        ),
    )
    parser.add_argument(
        "--explore-max-candidates",
        type=int,
        default=default_max_candidates,
        help=f"Max rotating exploration candidates per sweep (default: {default_max_candidates}).",
    )
    parser.add_argument(
        "--max-per-provider",
        type=int,
        default=None,
        help="Optional cap on sampled exploration candidates per provider.",
    )
    parser.add_argument(
        "--provider-cache", default=None, help="Path to provider_models_cache.json."
    )
    parser.add_argument("--explore-state", default=None, help="Path to explore_state.json.")
    parser.add_argument(
        "--clear-retired-model",
        action="append",
        default=[],
        metavar="PROVIDER|UPSTREAM_MODEL",
        help="Explicitly authorize one reappeared retired model for recovery probing (repeatable).",
    )


def extract_eval_explore_kwargs(
    args: Any, *, default_split: str, default_max_candidates: int
) -> dict[str, Any]:
    """Extract optional exploration keyword arguments from parsed CLI args."""
    if not getattr(args, "explore_discovered", False):
        return {}
    raw_cap = getattr(args, "max_per_provider", None)
    raw_cleared = getattr(args, "clear_retired_model", None) or ()
    return {
        "explore_discovered": True,
        "explore_split": str(getattr(args, "explore_split", default_split)),
        "explore_max_candidates": int(
            getattr(args, "explore_max_candidates", default_max_candidates)
        ),
        "explore_max_per_provider": int(raw_cap) if raw_cap is not None else None,
        "provider_cache_path": getattr(args, "provider_cache", None),
        "explore_state_path": getattr(args, "explore_state", None),
        "cleared_retired_models": [str(m).strip() for m in raw_cleared if str(m).strip()],
    }


def _index_exploration_tiers(
    exploration_plan: Mapping[str, Any],
) -> dict[tuple[str, str], tuple[str, str]]:
    return {
        (str(item.get("slot_id") or ""), str(item.get("upstream_model") or "")): (
            str(item.get("tier") or "explore"),
            str(item.get("provider") or ""),
        )
        for key in ("explore_variants", "recovery_variants")
        for item in exploration_plan.get(key) or ()
        if isinstance(item, Mapping)
    }


def _format_candidate_rec(pair: tuple[str, str], tier: str, prov: str, rate: float) -> str:
    label = f"{pair[0]}[{pair[1]}]"
    if tier == "recovery":
        return (
            f"[RECOVERY_READY] {label} ({prov}): {rate:.0%} pass — candidate for "
            "human-approved PR reactivation (catalogs unchanged)."
        )
    return (
        f"[ONBOARD_CANDIDATE] {label} ({prov}): {rate:.0%} pass — candidate for "
        "human-approved PR onboarding into catalogs/models/."
    )


def _run_passed(run: Mapping[str, Any]) -> bool:
    if "benchmark_passed" in run:
        return bool(run.get("benchmark_passed"))
    return run.get("status") == "ok" and run.get("agreement_status") == "agreed"


def build_exploration_recommendations(
    runs: Sequence[Mapping[str, Any]], exploration_plan: Mapping[str, Any] | None
) -> list[str]:
    """Emit redacted scoreboard onboarding/recovery recommendations with zero catalog mutation."""
    if not isinstance(exploration_plan, Mapping) or not exploration_plan.get("enabled"):
        return []
    tier_by_pair = _index_exploration_tiers(exploration_plan)
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for run in runs:
        pair = (str(run.get("base_slot_id") or ""), str(run.get("upstream_model_override") or ""))
        if pair in tier_by_pair:
            grouped.setdefault(pair, []).append(run)
    recs: list[str] = []
    for pair, items in sorted(grouped.items()):
        rate = sum(int(_run_passed(r)) for r in items) / len(items) if items else 0.0
        if rate >= ONBOARD_PASS_RATE_FLOOR:
            tier, prov = tier_by_pair[pair]
            recs.append(_format_candidate_rec(pair, tier, prov, rate))
    return recs


def format_duplicate_alias_line(redacted: Mapping[str, Any]) -> str | None:
    """Format compact skipped duplicate local alias line when aliases were deduplicated."""
    dups = redacted.get("skipped_duplicate_aliases")
    if not isinstance(dups, Sequence) or isinstance(dups, str | bytes) or not dups:
        return None
    dup_desc = ", ".join(
        f"{d.get('slot_id')}->{d.get('kept_slot_id')}"
        for d in dups
        if isinstance(d, Mapping) and d.get("slot_id")
    )
    return f"Skipped duplicate local aliases: {dup_desc}" if dup_desc else None


def _exploration_extra_notes(exp: Mapping[str, Any]) -> list[str]:
    extras: list[str] = []
    if (share := exp.get("discovery_share")) is not None:
        extras.append(f"discovery_share={float(share):.0%}")
    if (zeros := exp.get("zero_sample_targets")) is not None:
        extras.append(f"zero_sample_targets={int(zeros)}")
    if (benched := exp.get("benched_proven_items")) is not None:
        extras.append(f"benched_proven_items={int(benched)}")
    if cooling := exp.get("skipped_cooling_providers"):
        extras.append(f"skipped cooling: {', '.join(str(p) for p in cooling)}")
    by_mod = exp.get("skipped_by_modality")
    if isinstance(by_mod, Mapping) and by_mod:
        parts = [f"{m}={len(v)}" for m, v in sorted(by_mod.items()) if isinstance(v, list) and v]
        if parts:
            extras.append(f"skipped non-chat: {', '.join(parts)}")
    return extras


def format_exploration_line(redacted: Mapping[str, Any]) -> str | None:
    """Format compact exploration rotation summary line for the scoreboard."""
    exp = redacted.get("exploration")
    if not isinstance(exp, Mapping) or not exp.get("enabled"):
        return None
    split = str(exp.get("split") or "auto")
    exp_n = len(exp.get("explore_variants") or ())
    rec_n = len(exp.get("recovery_variants") or ())
    provs = ", ".join(str(p) for p in (exp.get("providers_sampled") or ())) or "none"
    extras = _exploration_extra_notes(exp)
    detail = f"; {'; '.join(extras)}" if extras else ""
    return (
        f"Exploration rotation ({split}): {exp_n} explore, {rec_n} recovery "
        f"(providers: {provs}{detail})"
    )


__all__ = [
    "ONBOARD_PASS_RATE_FLOOR",
    "add_eval_exploration_args",
    "build_exploration_recommendations",
    "extract_eval_explore_kwargs",
    "format_duplicate_alias_line",
    "format_exploration_line",
]
