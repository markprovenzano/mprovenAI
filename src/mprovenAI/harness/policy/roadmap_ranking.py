"""Deterministic roadmap slice scoring, ranking, and next-slice selection."""

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.policy.constants import (
    PRIORITY_SIGNAL_KEYS,
    ROADMAP_CATALOG_PATH,
    ROADMAP_COMPLETED_CATALOG_PATH,
)
from mprovenAI.harness.policy.roadmap_validation import (
    _is_unit_number,
    _merge_prioritization_policy,
    validate_roadmap_prioritization_policy,
)
from mprovenAI.harness.policy.support import _load_json_dict


def _slice_dependency_state(
    slice_entry: Mapping[str, Any],
    completed_ids: set[str],
) -> tuple[bool, list[str]]:
    """Return ``(all_satisfied, unsatisfied_ids)`` for a slice's declared dependencies."""
    raw_deps = slice_entry.get("dependencies", [])
    if not isinstance(raw_deps, list):
        return True, []
    unsatisfied = [
        str(dep).strip()
        for dep in raw_deps
        if isinstance(dep, str) and dep.strip() and str(dep).strip() not in completed_ids
    ]
    return (not unsatisfied), unsatisfied


def _rank_context_fields(slice_entry: Mapping[str, Any]) -> dict[str, Any]:
    """Copy optional epic and activation triggers onto a scored slice."""
    extra: dict[str, Any] = {}
    epic = slice_entry.get("epic")
    if isinstance(epic, str) and epic.strip():
        extra["epic"] = epic.strip()
    triggers = slice_entry.get("activation_triggers")
    if isinstance(triggers, list):
        extra["activation_triggers"] = list(triggers)
    return extra


def _compute_signal_breakdown(
    signals: Mapping[str, Any],
    weights: Mapping[str, Any],
) -> tuple[float, dict[str, float]]:
    """Compute weighted raw priority score and per-signal contribution breakdown."""
    breakdown: dict[str, float] = {}
    raw_score = 0.0
    for key in PRIORITY_SIGNAL_KEYS:
        val = float(signals[key]) if _is_unit_number(signals.get(key)) else 0.5
        weight = float(weights[key]) if _is_unit_number(weights.get(key)) else 0.0
        breakdown[key] = round(val * weight, 6)
        raw_score += val * weight
    return raw_score, breakdown


def score_roadmap_slice(
    slice_entry: Mapping[str, Any],
    prioritization_policy: Mapping[str, Any] | None = None,
    *,
    completed_slice_ids: Collection[str] = (),
    catalog_index: int = 0,
    respect_dependencies: bool | None = None,
) -> dict[str, Any]:
    """Compute deterministic composite priority score for one slice from catalog signals."""
    policy = _merge_prioritization_policy(prioritization_policy)
    raw_signals = slice_entry.get("priority_signals")
    signals: Mapping[str, Any] = raw_signals if isinstance(raw_signals, Mapping) else {}
    raw_score, breakdown = _compute_signal_breakdown(signals, policy["weights"])

    completed_set = {str(item).strip() for item in completed_slice_ids if str(item).strip()}
    deps_ok, unsatisfied = _slice_dependency_state(slice_entry, completed_set)
    enforce_deps = (
        bool(policy.get("enforce_dependency_readiness", True))
        if respect_dependencies is None
        else bool(respect_dependencies)
    )
    penalty = (
        float(policy.get("dependency_blocked_penalty", 0.5))
        if (enforce_deps and not deps_ok)
        else 0.0
    )
    effective_score = max(0.0, raw_score - penalty)

    status = str(slice_entry.get("status", "planned")).strip()
    deferred_statuses = {
        str(item).strip() for item in policy.get("deferred_statuses", ["deferred"])
    }
    raw_tier = str(signals.get("priority_tier", "")).strip()
    is_deferred = status in deferred_statuses or raw_tier == "deferred"
    scored = {
        "slice_id": str(slice_entry.get("slice_id", "")).strip(),
        "title": str(slice_entry.get("title", "")).strip(),
        "status": status,
        "priority_tier": raw_tier or ("deferred" if is_deferred else "near_term"),
        "raw_score": round(raw_score, 6),
        "effective_score": round(effective_score, 6),
        "dependencies_satisfied": deps_ok,
        "unsatisfied_dependencies": unsatisfied,
        "deferred": is_deferred,
        "catalog_index": catalog_index,
        "signal_breakdown": breakdown,
    }
    scored.update(_rank_context_fields(slice_entry))
    return scored


def _slice_sort_key(scored: Mapping[str, Any], tie_breaker: str) -> tuple[int, float, int | str]:
    """Build deterministic sort key placing ready non-deferred higher-scoring slices first."""
    deferred_bucket = 1 if scored["deferred"] else 0
    tie_val: int | str = (
        int(scored["catalog_index"]) if tie_breaker == "catalog_order" else str(scored["slice_id"])
    )
    return (deferred_bucket, -float(scored["effective_score"]), tie_val)


def rank_roadmap_slices(  # noqa: PLR0913
    slices: Sequence[Mapping[str, Any]],
    prioritization_policy: Mapping[str, Any] | None = None,
    *,
    completed_slice_ids: Collection[str] = (),
    include_in_progress: bool = False,
    include_deferred: bool = False,
    respect_dependencies: bool | None = None,
) -> list[dict[str, Any]]:
    """Rank forward roadmap slices dynamically from declarative catalog priority signals."""
    policy = _merge_prioritization_policy(prioritization_policy)
    allowed_statuses = {"planned"}
    if include_in_progress:
        allowed_statuses.add("in_progress")
    if include_deferred:
        allowed_statuses.update(
            str(s).strip() for s in policy.get("deferred_statuses", ["deferred"])
        )

    scored: list[dict[str, Any]] = []
    for index, entry in enumerate(slices):
        if not isinstance(entry, Mapping):
            continue
        status = str(entry.get("status", "")).strip()
        if status not in allowed_statuses:
            continue
        scored.append(
            score_roadmap_slice(
                entry,
                policy,
                completed_slice_ids=completed_slice_ids,
                catalog_index=index,
                respect_dependencies=respect_dependencies,
            )
        )

    tie_breaker = str(policy.get("tie_breaker", "slice_id_asc")).strip()
    scored.sort(key=lambda item: _slice_sort_key(item, tie_breaker))
    for rank_idx, item in enumerate(scored, start=1):
        item["rank"] = rank_idx
    return scored


def _load_roadmap_stores_for_selection(
    active_path: Path,
    comp_path: Path,
) -> tuple[list[Any], set[str], dict[str, Any], list[str]]:
    """Load forward slices, completed slice IDs, and validated prioritization policy."""
    active_data, active_err = _load_json_dict(active_path)
    comp_data, comp_err = _load_json_dict(comp_path)
    errors = [err for err in (active_err, comp_err) if err is not None]
    if errors or active_data is None or comp_data is None:
        return [], set(), {}, errors

    raw_slices = active_data.get("slices")
    raw_completed = comp_data.get("completed_slices")
    if not isinstance(raw_slices, list) or not isinstance(raw_completed, list):
        return (
            [],
            set(),
            {},
            ["roadmap catalogs require valid 'slices' and 'completed_slices' arrays"],
        )

    policy = _merge_prioritization_policy(active_data.get("prioritization_policy"))
    policy_errors = validate_roadmap_prioritization_policy(policy, raw_slices)
    if policy_errors:
        return [], set(), policy, policy_errors

    completed_ids = {
        str(item["slice_id"]).strip()
        for item in raw_completed
        if isinstance(item, Mapping) and isinstance(item.get("slice_id"), str)
    }
    return raw_slices, completed_ids, policy, []


def select_next_roadmap_slice(
    base_dir: Path = Path("."),
    *,
    roadmap_path: Path | None = None,
    completed_roadmap_path: Path | None = None,
    include_in_progress: bool = False,
    include_deferred: bool = False,
) -> dict[str, Any]:
    """Select the highest-priority open roadmap slice dynamically from disk catalogs."""
    active_path = roadmap_path or (base_dir / ROADMAP_CATALOG_PATH)
    comp_path = completed_roadmap_path or (base_dir / ROADMAP_COMPLETED_CATALOG_PATH)
    raw_slices, completed_ids, policy, errors = _load_roadmap_stores_for_selection(
        active_path, comp_path
    )
    if errors:
        return {
            "status": "error",
            "selected_slice": None,
            "ranked_slices": [],
            "deferred_slices": [],
            "policy_version": policy.get("policy_version"),
            "errors": errors,
        }

    ranked = rank_roadmap_slices(
        raw_slices,
        policy,
        completed_slice_ids=completed_ids,
        include_in_progress=include_in_progress,
        include_deferred=include_deferred,
    )
    all_with_deferred = rank_roadmap_slices(
        raw_slices,
        policy,
        completed_slice_ids=completed_ids,
        include_in_progress=False,
        include_deferred=True,
    )
    deferred_only = [item for item in all_with_deferred if item["deferred"]]
    selected = ranked[0] if ranked else None
    return {
        "status": "selected" if selected is not None else "empty",
        "selected_slice": selected,
        "ranked_slices": ranked,
        "deferred_slices": deferred_only,
        "policy_version": policy.get("policy_version"),
        "errors": [],
    }
