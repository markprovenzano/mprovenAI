"""Catalog-driven evaluation case builders and sweep job scheduling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .checker_scoring import rank_checker_candidates
from .format_cases import collect_dimension_buckets, rank_catalog_cases_by_coverage
from .local_schedule import (
    _catalog_index,
    clean_slots,
    discovered_local_pairs,
    group_local_jobs_by_model,
    partition_local_wall_clock_budget,
    resolved_backends,  # noqa: F401
)
from .variants import format_variant_label

DEFAULT_ROLES_CATALOG_PATH = Path("catalogs/roles.json")
DEFAULT_SKILLS_CATALOG_PATH = Path("catalogs/skills.json")
DEFAULT_MAX_CASES = 3


def load_required_catalog(
    supplied: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    default_path: Path,
) -> Mapping[str, Any] | Sequence[Mapping[str, Any]]:
    """Return ``supplied`` catalog or load ``default_path`` via ``load_catalog_payload``."""
    if supplied is not None:
        return supplied
    loaded, err = load_catalog_payload(default_path)
    if err is not None or loaded is None:
        raise ValueError(err or f"expected catalog mapping at {default_path}")
    return loaded


def _load_mapping_catalog(
    supplied: Mapping[str, Any] | None, default_path: Path
) -> Mapping[str, Any]:
    if isinstance(loaded := load_required_catalog(supplied, default_path), Mapping):
        return loaded
    raise ValueError(f"expected JSON object catalog at {default_path}")


def interleave_dimension_buckets(
    buckets: Sequence[Sequence[Mapping[str, Any]]],
    *,
    max_cases: int,
    coverage: Any = None,
    targeting_mode: str = "uniform",
    guarantee_all_dimensions: bool = False,
) -> list[dict[str, Any]]:
    """Guarantee one least-sampled case per requested dimension ahead of overflow capping."""
    non_empty = [list(b) for b in buckets if b]
    if not non_empty:
        return []
    guaranteed = [dict(b[0]) for b in non_empty]
    overflow = [
        dict(b[idx])
        for idx in range(1, max(len(b) for b in non_empty))
        for b in non_empty
        if idx < len(b)
    ]
    ranked_overflow = rank_catalog_cases_by_coverage(
        overflow, coverage=coverage, targeting_mode=targeting_mode
    )
    cap = max(1, int(max_cases))
    effective_cap = max(cap, len(guaranteed)) if guarantee_all_dimensions else cap
    return [*guaranteed, *ranked_overflow][:effective_cap]


def build_role_and_skill_cases(  # noqa: PLR0913
    *,
    include_roles: bool = False,
    include_skills: bool = False,
    include_formats: bool = False,
    max_cases: int = DEFAULT_MAX_CASES,
    roles_catalog: Mapping[str, Any] | None = None,
    skills_catalog: Mapping[str, Any] | None = None,
    input_formats_catalog: Mapping[str, Any] | None = None,
    output_formats_catalog: Mapping[str, Any] | None = None,
    tools_catalog: Mapping[str, Any] | None = None,
    roles_catalog_path: Path = DEFAULT_ROLES_CATALOG_PATH,
    skills_catalog_path: Path = DEFAULT_SKILLS_CATALOG_PATH,
    coverage: Any = None,
    targeting_mode: str = "uniform",
) -> list[dict[str, Any]]:
    """Build interleaved role, skill, format, and tool cases ranked least-sampled-first."""
    cap = max(1, int(max_cases))
    buckets = collect_dimension_buckets(
        include_roles=include_roles,
        include_skills=include_skills,
        include_formats=include_formats,
        roles_catalog=roles_catalog,
        skills_catalog=skills_catalog,
        input_formats_catalog=input_formats_catalog,
        output_formats_catalog=output_formats_catalog,
        tools_catalog=tools_catalog,
        roles_catalog_path=roles_catalog_path,
        skills_catalog_path=skills_catalog_path,
        coverage=coverage,
        targeting_mode=targeting_mode,
        load_mapping_fn=_load_mapping_catalog,
    )
    guarantee_all = bool(include_formats and include_roles and include_skills)
    return interleave_dimension_buckets(
        buckets,
        max_cases=cap,
        coverage=coverage,
        targeting_mode=targeting_mode,
        guarantee_all_dimensions=guarantee_all,
    )


def build_eval_cases(  # noqa: PLR0913
    include_roles: bool = False,
    include_skills: bool = False,
    max_cases: int = DEFAULT_MAX_CASES,
    *,
    include_formats: bool = False,
    roles_catalog: Mapping[str, Any] | None = None,
    skills_catalog: Mapping[str, Any] | None = None,
    input_formats_catalog: Mapping[str, Any] | None = None,
    output_formats_catalog: Mapping[str, Any] | None = None,
    tools_catalog: Mapping[str, Any] | None = None,
    roles_catalog_path: Path = DEFAULT_ROLES_CATALOG_PATH,
    skills_catalog_path: Path = DEFAULT_SKILLS_CATALOG_PATH,
    coverage: Any = None,
    targeting_mode: str = "uniform",
) -> list[dict[str, Any]]:
    """Build deterministic eval cases with optional dynamic role, skill, and format cases."""
    cap = max(1, int(max_cases))
    baseline: dict[str, Any] = {
        "case_id": "baseline_structured_handoff",
        "kind": "baseline",
        "role_id": None,
        "skill_id": None,
        "delegation_tier": None,
        "step_name": "eval_baseline_structured_handoff",
        "prompt": (
            "Emit one compact JSON object with keys summary, status, and next_action confirming "
            "the projected ledger phase transition in clear affirmative language."
        ),
        "input_text": (
            "Projected slice: phase=INIT, artifact=eval_probe, goal=verify compact JSON "
            "compliance and affirmative handoff discipline."
        ),
        "checker_prompt": (
            "Verify the draft matches the projected slice accurately with affirmative phrasing "
            "and return a strict AuditVerdict JSON object."
        ),
    }
    cases: list[dict[str, Any]] = [baseline]
    if include_roles or include_skills or include_formats:
        dim_cases = build_role_and_skill_cases(
            include_roles=include_roles,
            include_skills=include_skills,
            include_formats=include_formats,
            max_cases=max(1, cap - 1),
            roles_catalog=roles_catalog,
            skills_catalog=skills_catalog,
            input_formats_catalog=input_formats_catalog,
            output_formats_catalog=output_formats_catalog,
            tools_catalog=tools_catalog,
            roles_catalog_path=roles_catalog_path,
            skills_catalog_path=skills_catalog_path,
            coverage=coverage,
            targeting_mode=targeting_mode,
        )
        cases.extend(dim_cases)
        if include_formats and include_roles and include_skills:
            return cases[: max(cap, 1 + len(dim_cases))]
    return cases[:cap]


def _checker_candidates(
    drafter_id: str, discovery: Mapping[str, Any], *, rotate: bool
) -> list[str]:
    if rotate:
        selected = [s for s in discovery.get("selected_slots", []) if s != drafter_id]
        if selected:
            return selected
    return [s for s in discovery.get("all_ready_slots", []) if s != drafter_id]


def _pick_checker(  # noqa: PLR0913
    drafter_id: str,
    *,
    drafter_upstream: str | None = None,
    explicit: str | None,
    discovery: Mapping[str, Any],
    offset: int,
    rotate: bool,
    models_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    candidates = _checker_candidates(drafter_id, discovery, rotate=rotate)
    if not candidates:
        return drafter_id
    if not models_by_id:
        return candidates[offset % len(candidates)]
    ranked = rank_checker_candidates(
        drafter_id,
        candidates,
        models_by_id,
        drafter_upstream=drafter_upstream,
        slot_upstreams=discovery.get("slot_upstream_models"),
        slot_endpoints=discovery.get("resolved_local_endpoints"),
        loaded_local_models=discovery.get("loaded_local_models"),
        local_slot_ids=discovery.get("local_slots"),
        feedback=feedback,
        quota_state=quota_state,
    )
    ordered = [str(r["slot_id"]) for r in ranked] or candidates
    return ordered[offset % len(ordered)]


def _intersect_ordered(items: Sequence[str], allowed: set[str]) -> list[str]:
    return [item for item in items if item in allowed]


def filter_scoped_slots(
    all_local: list[str], all_cloud: list[str], scope: str, explicit_slots: Sequence[str]
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Filter discovered local and cloud slots by ``scope`` and optional ``explicit_slots``."""
    scoped_local = list(all_local) if scope in {"all", "local"} else []
    scoped_cloud = list(all_cloud) if scope in {"all", "cloud"} else []
    if not (wanted := clean_slots(explicit_slots)):
        return scoped_local, scoped_cloud, [*scoped_local, *scoped_cloud], []
    wanted_set = set(wanted)
    scoped_local, scoped_cloud = (
        _intersect_ordered(scoped_local, wanted_set),
        _intersect_ordered(scoped_cloud, wanted_set),
    )
    ready_union = set(scoped_local) | set(scoped_cloud)
    return (
        scoped_local,
        scoped_cloud,
        _intersect_ordered(wanted, ready_union),
        [s for s in wanted if s not in ready_union],
    )


def _resolve_sweep_targets(
    discovery: Mapping[str, Any],
    variant_specs: Sequence[tuple[str, str]],
    *,
    include_selected_with_variants: bool = False,
) -> list[tuple[str, str | None]]:
    """Resolve ordered ``(slot_id, upstream_model_override)`` targets for sweep jobs."""
    ready_set = set(discovery["all_ready_slots"])
    if not variant_specs:
        targets: list[tuple[str, str | None]] = [(s, None) for s in discovery["selected_slots"]]
        targets.extend(
            (sid, up)
            for sid, up in discovered_local_pairs(discovery)
            if sid in ready_set and (sid, up) not in targets
        )
        return targets
    base_ids = (
        clean_slots(discovery.get("selected_slots"))
        if include_selected_with_variants
        else clean_slots(discovery.get("explicit_base_slots"))
    )
    targets = [(s, None) for s in base_ids if s in ready_set]
    targets.extend((s, u) for s, u in variant_specs if s in ready_set)
    return targets


def schedule_sweep_jobs(  # noqa: PLR0913
    discovery: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]],
    *,
    passes: int,
    checker_slot_id: str | None,
    rotate_checker: bool,
    variant_specs: Sequence[tuple[str, str]] = (),
    include_selected_with_variants: bool = False,
    local_sample_counts: Mapping[Any, int] | None = None,
    explore_variant_pairs: set[tuple[str, str]] | None = None,
    models_catalog: Any = None,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    remaining_wall_clock_ms: float | None = None,
    targeting_mode: str = "uniform",
) -> list[dict[str, Any]]:
    """Build sweep jobs with data-driven checker selection and dynamic local budget slicing."""
    targets = _resolve_sweep_targets(
        discovery, variant_specs, include_selected_with_variants=include_selected_with_variants
    )
    by_id = _catalog_index(models_catalog) if models_catalog is not None else {}
    exp_pairs = explore_variant_pairs or set()
    jobs = [
        {
            "pass_index": pass_idx,
            "case": case,
            "slot_id": slot_id,
            "upstream_model_override": upstream_ovr,
            "display_slot_id": format_variant_label(slot_id, upstream_ovr),
            "is_exploration_variant": bool(upstream_ovr and (slot_id, upstream_ovr) in exp_pairs),
            "checker_slot_id": _pick_checker(
                slot_id,
                drafter_upstream=upstream_ovr,
                explicit=checker_slot_id,
                discovery=discovery,
                offset=idx + pass_idx - 1 if rotate_checker else 0,
                rotate=rotate_checker and not checker_slot_id,
                models_by_id=by_id,
                feedback=feedback,
                quota_state=quota_state,
            ),
            "tested_role": "drafter",
        }
        for pass_idx in range(1, passes + 1)
        for case in cases
        for idx, (slot_id, upstream_ovr) in enumerate(targets)
    ]
    if not (local_slots := {str(s) for s in (discovery.get("all_ready_local_slots") or ())}):
        return jobs
    cloud_jobs, local_jobs = group_local_jobs_by_model(
        jobs,
        local_slots=local_slots,
        resolved_local=discovery.get("resolved_local_models"),
        slot_upstreams=discovery.get("slot_upstream_models"),
        preloaded_models=discovery.get("loaded_local_models"),
        sample_counts=local_sample_counts,
    )
    if remaining_wall_clock_ms is not None and (
        targeting_mode == "coverage" or len(local_jobs) > 1
    ):
        local_jobs = partition_local_wall_clock_budget(
            local_jobs,
            remaining_wall_clock_ms=remaining_wall_clock_ms,
            local_slots=local_slots,
            resolved_local=discovery.get("resolved_local_models"),
            slot_upstreams=discovery.get("slot_upstream_models"),
            preloaded_models=discovery.get("loaded_local_models"),
            feedback=feedback,
            models_catalog=models_catalog,
        )
    return [*cloud_jobs, *local_jobs]
