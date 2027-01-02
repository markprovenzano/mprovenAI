"""Role, skill, tool, and format eval case synthesis and sweep job scheduling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.scheduling.dimension_ranking import pick_sweep_checker as _pick_checker
from adapters.eval_parts.scheduling.dimension_ranking import (
    rank_catalog_cases_by_coverage,
    rank_dimension_buckets,
)
from adapters.eval_parts.scheduling.local_schedule import (
    _catalog_index,
    clean_slots,
    discovered_local_pairs,
    group_local_jobs_by_model,
    partition_local_wall_clock_budget,
)
from adapters.eval_parts.scheduling.variants import format_variant_label
from adapters.model_check_parts.skill_injection import format_skill_contract_block
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_INPUT_FORMATS_CATALOG_PATH = Path("catalogs/input_formats.json")

DEFAULT_OUTPUT_FORMATS_CATALOG_PATH = Path("catalogs/output_formats.json")

DEFAULT_TOOLS_CATALOG_PATH = Path("catalogs/tools.json")


def _base_case(  # noqa: PLR0913
    case_id: str,
    kind: str,
    step_name: str,
    *,
    prompt: str,
    input_text: str,
    checker_prompt: str,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "kind": kind,
        "role_id": None,
        "skill_id": None,
        "delegation_tier": None,
        "step_name": step_name,
        "prompt": prompt,
        "input_text": input_text,
        "checker_prompt": checker_prompt,
        **extra,
    }


def build_role_cases(roles_catalog: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build deterministic eval cases parameterized from ``catalogs/roles.json``."""
    raw = roles_catalog.get("roles")
    entries = [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
    cases: list[dict[str, Any]] = []
    for entry in entries:
        if not (role_id := str(entry.get("role_id") or "").strip()):
            continue
        role_name = str(entry.get("role_name") or role_id).strip()
        desc = str(entry.get("description") or "").strip()
        protocol = str(entry.get("thinking_protocol") or "structured_handoff").strip()
        tier = str(entry.get("delegation_tier") or "").strip() or None
        cases.append(
            _base_case(
                f"role:{role_id}",
                "role",
                f"eval_role_{role_id}",
                role_id=role_id,
                delegation_tier=tier,
                prompt=(
                    f"Act as cataloged role {role_name} ({role_id}) using {protocol}. "
                    "Emit one compact JSON object with keys summary, checks, and next_action "
                    "grounded strictly in the input."
                ),
                input_text=(
                    f"Role focus: {desc} Target artifact: deterministic slice requiring concise "
                    "affirmative output."
                ),
                checker_prompt=(
                    f"Verify the draft fulfills role {role_id} ({protocol}) with accurate, "
                    "affirmative JSON fields grounded in the input."
                ),
            )
        )
    return cases


def _skill_eval_prompt(skill_id: str, output_schema: str) -> tuple[str, bool]:
    schema = output_schema.strip().replace("\\", "/")
    if schema.endswith("step_decision.json"):
        return (
            f"Apply cataloged skill {skill_id}. Emit one compact JSON object with keys "
            "phase_delta, artifacts_added, and handoff_summary matching step_decision. "
            "artifacts_added is an array of strings. Optional disagreement_flags entries "
            "use source, summary, severity, and requires_ratchet."
        ), True
    return (
        f"Apply cataloged skill {skill_id}. Emit one compact JSON object with keys "
        "outcome and artifacts matching the skill purpose."
    ), False


def build_skill_cases(skills_catalog: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build deterministic eval cases from non-core and planned ``catalogs/skills.json`` items."""
    raw = skills_catalog.get("skills")
    entries = [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
    candidates = [
        e
        for e in entries
        if not bool(e.get("is_core", False)) and str(e.get("skill_id") or "").strip()
    ]
    candidates.sort(
        key=lambda item: (
            0 if str(item.get("status", "")).strip() == "planned" else 1,
            str(item.get("skill_id", "")).strip(),
        )
    )
    cases: list[dict[str, Any]] = []
    for entry in candidates:
        skill_id = str(entry["skill_id"]).strip()
        purpose = str(entry.get("purpose") or entry.get("description") or "").strip()
        exit_cond = str(entry.get("exit_condition") or "").strip()
        tier = str(entry.get("delegation_tier") or "").strip() or None
        prompt, expect_decision = _skill_eval_prompt(
            skill_id, str(entry.get("output_schema") or "")
        )
        contract_block = format_skill_contract_block(entry)
        input_text = contract_block or f"Skill purpose: {purpose} Exit condition: {exit_cond}"
        cases.append(
            _base_case(
                f"skill:{skill_id}",
                "skill",
                f"eval_skill_{skill_id.replace('-', '_')}",
                skill_id=skill_id,
                delegation_tier=tier,
                expect_step_decision=expect_decision,
                prompt=prompt,
                input_text=input_text,
                checker_prompt=(
                    f"Verify the draft satisfies skill {skill_id} contract and exit condition "
                    "accurately and return a strict AuditVerdict JSON object."
                ),
            )
        )
    return cases


def _load_optional_mapping(
    supplied: Mapping[str, Any] | None, default_path: Path
) -> Mapping[str, Any]:
    if isinstance(supplied, Mapping):
        return supplied
    loaded, err = load_catalog_payload(default_path)
    return loaded if err is None and isinstance(loaded, Mapping) else {}


def build_input_format_cases(
    input_formats_catalog: Mapping[str, Any] | None = None,
    *,
    catalog_path: Path = DEFAULT_INPUT_FORMATS_CATALOG_PATH,
) -> list[dict[str, Any]]:
    """Build deterministic compact-handoff eval cases from ``catalogs/input_formats.json``."""
    doc = _load_optional_mapping(input_formats_catalog, catalog_path)
    raw = doc.get("input_formats")
    entries = [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
    cases: list[dict[str, Any]] = []
    for entry in entries:
        fmt_id = str(entry.get("format_id") or "").strip()
        if not fmt_id:
            continue
        desc = str(entry.get("description") or "").strip()
        fields = ", ".join(str(f) for f in (entry.get("allowed_ledger_fields") or ())) or "phase"
        serial = str(entry.get("serialization") or "json").strip()
        cases.append(
            _base_case(
                f"input_format:{fmt_id}",
                "input_format",
                f"eval_input_format_{fmt_id}",
                tool_id=None,
                input_format_id=fmt_id,
                output_format_id="compact_ledger_delta",
                prompt=(
                    f"Consume input projection format {fmt_id} ({serial}) carrying fields "
                    f"[{fields}] and emit one compact JSON handoff object with keys summary, "
                    "status, and next_action strictly within the projected slice."
                ),
                input_text=f"Input format {fmt_id}: {desc} Allowed fields: {fields}.",
                checker_prompt=(
                    f"Verify the draft honors input format {fmt_id} boundaries and emits "
                    "compact affirmative JSON fields grounded in the slice."
                ),
            )
        )
    return cases


def build_output_format_cases(
    output_formats_catalog: Mapping[str, Any] | None = None,
    *,
    catalog_path: Path = DEFAULT_OUTPUT_FORMATS_CATALOG_PATH,
) -> list[dict[str, Any]]:
    """Build deterministic format-compliance eval cases from ``catalogs/output_formats.json``."""
    doc = _load_optional_mapping(output_formats_catalog, catalog_path)
    raw = doc.get("output_formats")
    entries = [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
    cases: list[dict[str, Any]] = []
    for entry in entries:
        fmt_id = str(entry.get("format_id") or "").strip()
        if not fmt_id:
            continue
        desc = str(entry.get("description") or "").strip()
        recipient = str(entry.get("recipient_type") or "machine").strip()
        fmt_type = str(entry.get("format_type") or "json_delta").strip()
        cases.append(
            _base_case(
                f"output_format:{fmt_id}",
                "output_format",
                f"eval_output_format_{fmt_id}",
                tool_id=None,
                input_format_id="minimal_ledger_slice",
                output_format_id=fmt_id,
                prompt=(
                    f"Emit one strict JSON object conforming to output format {fmt_id} "
                    f"({fmt_type} for {recipient}) with compact affirmative fields and no prose."
                ),
                input_text=f"Output format {fmt_id}: {desc}",
                checker_prompt=(
                    f"Verify the draft complies cleanly with output format {fmt_id} "
                    f"({fmt_type}) for recipient {recipient}."
                ),
            )
        )
    return cases


def build_tool_cases(
    tools_catalog: Mapping[str, Any] | None = None,
    *,
    catalog_path: Path = DEFAULT_TOOLS_CATALOG_PATH,
) -> list[dict[str, Any]]:
    """Build deterministic tool-contract eval cases read-only from ``catalogs/tools/``."""
    doc = _load_optional_mapping(tools_catalog, catalog_path)
    raw = doc.get("tools")
    entries = [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
    cases: list[dict[str, Any]] = []
    for entry in entries:
        tool_id = str(entry.get("tool_id") or "").strip()
        if not tool_id:
            continue
        desc = str(entry.get("description") or "").strip()
        category = str(entry.get("category") or "general").strip()
        mutability = str(entry.get("mutability") or "read_only").strip()
        cases.append(
            _base_case(
                f"tool:{tool_id}",
                "tool",
                f"eval_tool_{tool_id.replace('-', '_')}",
                tool_id=tool_id,
                input_format_id="minimal_ledger_slice",
                output_format_id="compact_ledger_delta",
                delegation_tier=str(entry.get("delegation_tier") or "").strip() or None,
                prompt=(
                    f"Plan one safe invocation of cataloged tool {tool_id} ({category}, "
                    f"{mutability}). Emit one compact JSON object with keys tool_id, arguments, "
                    "and expected_check grounded strictly in the tool contract."
                ),
                input_text=f"Tool {tool_id} ({category}, {mutability}): {desc}",
                checker_prompt=(
                    f"Verify the draft proposes a valid, safe invocation of tool {tool_id} "
                    "matching its catalog contract."
                ),
            )
        )
    return cases


def collect_dimension_buckets(  # noqa: PLR0913
    *,
    include_roles: bool,
    include_skills: bool,
    include_formats: bool,
    roles_catalog: Mapping[str, Any] | None,
    skills_catalog: Mapping[str, Any] | None,
    input_formats_catalog: Mapping[str, Any] | None,
    output_formats_catalog: Mapping[str, Any] | None,
    tools_catalog: Mapping[str, Any] | None,
    roles_catalog_path: Path,
    skills_catalog_path: Path,
    coverage: Any,
    targeting_mode: str,
    load_mapping_fn: Any,
) -> list[list[dict[str, Any]]]:
    """Build and dynamically deficit-rank per-dimension case buckets."""
    by_dim: dict[str, list[dict[str, Any]]] = {}
    if include_roles:
        by_dim["roles"] = build_role_cases(load_mapping_fn(roles_catalog, roles_catalog_path))
    if include_skills:
        by_dim["skills"] = build_skill_cases(load_mapping_fn(skills_catalog, skills_catalog_path))
    if include_formats:
        by_dim["input_formats"] = build_input_format_cases(input_formats_catalog)
        by_dim["output_formats"] = build_output_format_cases(output_formats_catalog)
        by_dim["tools"] = build_tool_cases(tools_catalog)
    ordered_raw = [by_dim[dim] for dim in sorted(by_dim) if by_dim[dim]]
    return rank_dimension_buckets(ordered_raw, coverage=coverage, targeting_mode=targeting_mode)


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


def _load_mapping_catalog(supplied: Mapping[str, Any] | None, path: Path) -> Mapping[str, Any]:
    if isinstance(loaded := load_required_catalog(supplied, path), Mapping):
        return loaded
    raise ValueError(f"expected JSON object catalog at {path}")


def interleave_dimension_buckets(
    buckets: Sequence[Sequence[Mapping[str, Any]]],
    *,
    max_cases: int,
    coverage: Any = None,
    targeting_mode: str = "uniform",
    guarantee_all_dimensions: bool = True,
) -> list[dict[str, Any]]:
    """Guarantee one least-sampled case per requested dimension in dynamic deficit order."""
    ordered = rank_dimension_buckets(buckets, coverage=coverage, targeting_mode=targeting_mode)
    if not ordered:
        return []
    guaranteed = [dict(b[0]) for b in ordered]
    overflow = [
        dict(b[idx])
        for idx in range(1, max(len(b) for b in ordered))
        for b in ordered
        if idx < len(b)
    ]
    ranked_overflow = rank_catalog_cases_by_coverage(
        overflow, coverage=coverage, targeting_mode=targeting_mode
    )
    cap = max(1, int(max_cases))
    return [*guaranteed, *ranked_overflow][
        : max(cap, len(guaranteed)) if guarantee_all_dimensions else cap
    ]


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
    return interleave_dimension_buckets(
        buckets,
        max_cases=cap,
        coverage=coverage,
        targeting_mode=targeting_mode,
        guarantee_all_dimensions=True,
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
        return cases[: max(cap, 1 + len(dim_cases))]
    return cases[:cap]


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
    jobs: list[dict[str, Any]] = []
    for pass_idx in range(1, passes + 1):
        for case in cases:
            for idx, (slot_id, upstream_ovr) in enumerate(targets):
                checker_id, local_fb = _pick_checker(
                    slot_id,
                    drafter_upstream=upstream_ovr,
                    explicit=checker_slot_id,
                    discovery=discovery,
                    offset=idx + pass_idx - 1 if rotate_checker else 0,
                    rotate=rotate_checker and not checker_slot_id,
                    models_by_id=by_id,
                    feedback=feedback,
                    quota_state=quota_state,
                )
                jobs.append(
                    {
                        "pass_index": pass_idx,
                        "case": case,
                        "slot_id": slot_id,
                        "upstream_model_override": upstream_ovr,
                        "display_slot_id": format_variant_label(slot_id, upstream_ovr),
                        "is_exploration_variant": bool(
                            upstream_ovr and (slot_id, upstream_ovr) in exp_pairs
                        ),
                        "checker_slot_id": checker_id,
                        "local_checker_fallback": local_fb,
                        "tested_role": "drafter",
                    }
                )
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


__all__ = [
    "DEFAULT_INPUT_FORMATS_CATALOG_PATH",
    "DEFAULT_MAX_CASES",
    "DEFAULT_OUTPUT_FORMATS_CATALOG_PATH",
    "DEFAULT_ROLES_CATALOG_PATH",
    "DEFAULT_SKILLS_CATALOG_PATH",
    "DEFAULT_TOOLS_CATALOG_PATH",
    "build_eval_cases",
    "build_input_format_cases",
    "build_output_format_cases",
    "build_role_and_skill_cases",
    "build_role_cases",
    "build_skill_cases",
    "build_tool_cases",
    "collect_dimension_buckets",
    "filter_scoped_slots",
    "interleave_dimension_buckets",
    "load_required_catalog",
    "rank_catalog_cases_by_coverage",
    "rank_dimension_buckets",
    "schedule_sweep_jobs",
]
