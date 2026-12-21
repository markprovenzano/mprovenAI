"""Catalog-driven evaluation case builders and sweep job scheduling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.skill_injection import format_skill_contract_block
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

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
    loaded = load_required_catalog(supplied, default_path)
    if isinstance(loaded, Mapping):
        return loaded
    raise ValueError(f"expected JSON object catalog at {default_path}")


def _build_role_cases(roles_catalog: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build deterministic eval cases parameterized from ``catalogs/roles.json``."""
    raw = roles_catalog.get("roles")
    entries = [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
    cases: list[dict[str, Any]] = []
    for entry in entries:
        role_id = str(entry.get("role_id") or "").strip()
        if not role_id:
            continue
        role_name = str(entry.get("role_name") or role_id).strip()
        desc = str(entry.get("description") or "").strip()
        protocol = str(entry.get("thinking_protocol") or "structured_handoff").strip()
        tier = str(entry.get("delegation_tier") or "").strip() or None
        cases.append(
            {
                "case_id": f"role:{role_id}",
                "kind": "role",
                "role_id": role_id,
                "skill_id": None,
                "delegation_tier": tier,
                "step_name": f"eval_role_{role_id}",
                "prompt": (
                    f"Act as cataloged role {role_name} ({role_id}) using {protocol}. "
                    "Emit one compact JSON object with keys summary, checks, and next_action "
                    "grounded strictly in the input."
                ),
                "input_text": (
                    f"Role focus: {desc} Target artifact: deterministic slice requiring concise "
                    "affirmative output."
                ),
                "checker_prompt": (
                    f"Verify the draft fulfills role {role_id} ({protocol}) with accurate, "
                    "affirmative JSON fields grounded in the input."
                ),
            }
        )
    return cases


def _skill_eval_prompt(skill_id: str, output_schema: str) -> tuple[str, bool]:
    """Return a skill eval prompt aligned to the cataloged output schema."""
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


def _build_skill_cases(skills_catalog: Mapping[str, Any]) -> list[dict[str, Any]]:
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
        input_text = (
            contract_block
            if contract_block
            else f"Skill purpose: {purpose} Exit condition: {exit_cond}"
        )
        cases.append(
            {
                "case_id": f"skill:{skill_id}",
                "kind": "skill",
                "role_id": None,
                "skill_id": skill_id,
                "delegation_tier": tier,
                "step_name": f"eval_skill_{skill_id.replace('-', '_')}",
                "expect_step_decision": expect_decision,
                "prompt": prompt,
                "input_text": input_text,
                "checker_prompt": (
                    f"Verify the draft satisfies skill {skill_id} contract and exit condition "
                    "accurately and return a strict AuditVerdict JSON object."
                ),
            }
        )
    return cases


def build_role_and_skill_cases(  # noqa: PLR0913
    *,
    include_roles: bool = False,
    include_skills: bool = False,
    max_cases: int = DEFAULT_MAX_CASES,
    roles_catalog: Mapping[str, Any] | None = None,
    skills_catalog: Mapping[str, Any] | None = None,
    roles_catalog_path: Path = DEFAULT_ROLES_CATALOG_PATH,
    skills_catalog_path: Path = DEFAULT_SKILLS_CATALOG_PATH,
) -> list[dict[str, Any]]:
    """Build interleaved role and non-core/planned skill cases up to ``max_cases``."""
    cap = max(1, int(max_cases))
    r_cat = _load_mapping_catalog(roles_catalog, roles_catalog_path) if include_roles else {}
    s_cat = _load_mapping_catalog(skills_catalog, skills_catalog_path) if include_skills else {}
    role_cases = _build_role_cases(r_cat) if include_roles else []
    skill_cases = _build_skill_cases(s_cat) if include_skills else []
    extra: list[dict[str, Any]] = []
    for idx in range(max(len(role_cases), len(skill_cases))):
        if idx < len(role_cases):
            extra.append(role_cases[idx])
        if idx < len(skill_cases):
            extra.append(skill_cases[idx])
        if len(extra) >= cap:
            break
    return extra[:cap]


def build_eval_cases(  # noqa: PLR0913
    include_roles: bool = False,
    include_skills: bool = False,
    max_cases: int = DEFAULT_MAX_CASES,
    *,
    roles_catalog: Mapping[str, Any] | None = None,
    skills_catalog: Mapping[str, Any] | None = None,
    roles_catalog_path: Path = DEFAULT_ROLES_CATALOG_PATH,
    skills_catalog_path: Path = DEFAULT_SKILLS_CATALOG_PATH,
) -> list[dict[str, Any]]:
    """Build deterministic eval cases with optional dynamic role and skill parameterization."""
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
    if include_roles or include_skills:
        cases.extend(
            build_role_and_skill_cases(
                include_roles=include_roles,
                include_skills=include_skills,
                max_cases=max(1, cap - 1),
                roles_catalog=roles_catalog,
                skills_catalog=skills_catalog,
                roles_catalog_path=roles_catalog_path,
                skills_catalog_path=skills_catalog_path,
            )
        )
    return cases[:cap]


def _checker_pool(drafter_id: str, discovery: Mapping[str, Any], *, rotate: bool) -> list[str]:
    """Return in-scope checker peers, keeping cloud drafters on cloud peers by default."""
    selected = [s for s in discovery.get("selected_slots", []) if s != drafter_id]
    if rotate and selected:
        return selected
    cloud_peers = [s for s in discovery["all_ready_cloud_slots"] if s != drafter_id]
    if drafter_id in set(discovery["all_ready_local_slots"]) or not cloud_peers:
        return [s for s in discovery["all_ready_slots"] if s != drafter_id]
    return cloud_peers


def _pick_checker(
    drafter_id: str,
    *,
    explicit: str | None,
    discovery: Mapping[str, Any],
    offset: int,
    rotate: bool,
) -> str:
    """Select an explicit checker or a distinct ready peer for this drafter."""
    if explicit and explicit.strip():
        return explicit.strip()
    pool = _checker_pool(drafter_id, discovery, rotate=rotate)
    return pool[offset % len(pool)] if pool else drafter_id


def clean_slots(raw: Any) -> list[str]:
    """Return deduplicated trimmed non-blank slot IDs from ``raw``."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return list(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))


def resolved_backends(doctor: Mapping[str, Any]) -> dict[str, str]:
    """Extract per-slot resolved secret backend mapping from ``run_runtime_doctor``."""
    diags = doctor.get("slot_diagnostics")
    if not isinstance(diags, Sequence) or isinstance(diags, str | bytes):
        return {}
    return {
        str(d["model_id"]).strip(): str(d["resolved_secret_backend"]).strip()
        for d in diags
        if isinstance(d, Mapping)
        and str(d.get("model_id") or "").strip()
        and str(d.get("resolved_secret_backend") or "").strip()
    }


def _intersect_ordered(items: Sequence[str], allowed: set[str]) -> list[str]:
    return [item for item in items if item in allowed]


def filter_scoped_slots(
    all_local: list[str], all_cloud: list[str], scope: str, explicit_slots: Sequence[str]
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Filter discovered local and cloud slots by ``scope`` and optional ``explicit_slots``."""
    scoped_local = list(all_local) if scope in {"all", "local"} else []
    scoped_cloud = list(all_cloud) if scope in {"all", "cloud"} else []
    wanted = clean_slots(explicit_slots)
    if not wanted:
        return scoped_local, scoped_cloud, [*scoped_local, *scoped_cloud], []
    wanted_set = set(wanted)
    scoped_local = _intersect_ordered(scoped_local, wanted_set)
    scoped_cloud = _intersect_ordered(scoped_cloud, wanted_set)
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
    if not variant_specs:
        return [(slot_id, None) for slot_id in discovery["selected_slots"]]
    ready_set = set(discovery["all_ready_slots"])
    base_ids = (
        clean_slots(discovery.get("selected_slots"))
        if include_selected_with_variants
        else clean_slots(discovery.get("explicit_base_slots"))
    )
    targets: list[tuple[str, str | None]] = [(s, None) for s in base_ids if s in ready_set]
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
) -> list[dict[str, Any]]:
    """Build ordered sweep jobs across passes, cases, slots, variants, and checker rotation."""
    targets = _resolve_sweep_targets(
        discovery, variant_specs, include_selected_with_variants=include_selected_with_variants
    )
    jobs: list[dict[str, Any]] = []
    for pass_idx in range(1, passes + 1):
        for case in cases:
            for idx, (slot_id, upstream_ovr) in enumerate(targets):
                offset = idx + pass_idx - 1 if rotate_checker else 0
                cid = _pick_checker(
                    slot_id,
                    explicit=checker_slot_id,
                    discovery=discovery,
                    offset=offset,
                    rotate=rotate_checker and not checker_slot_id,
                )
                jobs.append(
                    {
                        "pass_index": pass_idx,
                        "case": case,
                        "slot_id": slot_id,
                        "upstream_model_override": upstream_ovr,
                        "display_slot_id": format_variant_label(slot_id, upstream_ovr),
                        "checker_slot_id": cid,
                        "tested_role": "drafter",
                    }
                )
    return jobs
