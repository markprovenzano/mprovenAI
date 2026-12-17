"""Catalog-driven evaluation case builders and sweep job scheduling."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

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
    if not isinstance(loaded, Mapping):
        raise ValueError(f"expected JSON object catalog at {default_path}")
    return loaded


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
                "input_text": f"Skill purpose: {purpose} Exit condition: {exit_cond}",
                "checker_prompt": (
                    f"Verify the draft satisfies skill {skill_id} exit condition accurately and "
                    "return a strict AuditVerdict JSON object."
                ),
            }
        )
    return cases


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
    role_cases = (
        _build_role_cases(_load_mapping_catalog(roles_catalog, roles_catalog_path))
        if include_roles
        else []
    )
    skill_cases = (
        _build_skill_cases(_load_mapping_catalog(skills_catalog, skills_catalog_path))
        if include_skills
        else []
    )
    for index in range(max(len(role_cases), len(skill_cases))):
        if index < len(role_cases):
            cases.append(role_cases[index])
        if index < len(skill_cases):
            cases.append(skill_cases[index])
        if len(cases) >= cap:
            break
    return cases[:cap]


def _pick_checker(
    drafter_id: str, *, explicit: str | None, discovery: Mapping[str, Any], offset: int
) -> str:
    """Select explicit or distinct ready checker slot (preferring cloud peers for cloud)."""
    if explicit and explicit.strip():
        return explicit.strip()
    local_set = set(discovery["all_ready_local_slots"])
    cloud_peers = [s for s in discovery["all_ready_cloud_slots"] if s != drafter_id]
    all_peers = [s for s in discovery["all_ready_slots"] if s != drafter_id]
    pool = cloud_peers if (drafter_id not in local_set and cloud_peers) else all_peers
    return pool[offset % len(pool)] if pool else drafter_id


def _append_checker_rotation_jobs(
    jobs: list[dict[str, Any]],
    discovery: Mapping[str, Any],
    seen_checkers: set[str],
    pass_index: int,
    case: Mapping[str, Any],
) -> None:
    """Ensure every selected slot also runs in the checker role when rotating checkers."""
    selected = list(discovery["selected_slots"])
    all_ready = list(discovery["all_ready_slots"])
    for idx, slot_id in enumerate(selected):
        if slot_id in seen_checkers:
            continue
        peers = [s for s in all_ready if s != slot_id]
        if not peers:
            continue
        jobs.append(
            {
                "pass_index": pass_index,
                "case": case,
                "slot_id": peers[idx % len(peers)],
                "checker_slot_id": slot_id,
                "tested_role": "checker_rotation",
            }
        )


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
    discovery: Mapping[str, Any], variant_specs: Sequence[tuple[str, str]]
) -> list[tuple[str, str | None]]:
    """Resolve ordered ``(slot_id, upstream_model_override)`` targets for sweep jobs."""
    if not variant_specs:
        return [(slot_id, None) for slot_id in discovery["selected_slots"]]
    ready_set = set(discovery["all_ready_slots"])
    base_explicit = clean_slots(discovery.get("explicit_base_slots"))
    targets: list[tuple[str, str | None]] = [(s, None) for s in base_explicit if s in ready_set]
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
) -> list[dict[str, Any]]:
    """Build ordered sweep jobs across passes, cases, slots, variants, and checker rotation."""
    targets = _resolve_sweep_targets(discovery, variant_specs)
    all_ready = list(discovery["all_ready_slots"])
    jobs: list[dict[str, Any]] = []
    for pass_idx in range(1, passes + 1):
        for case in cases:
            seen_checkers: set[str] = set()
            for idx, (slot_id, upstream_ovr) in enumerate(targets):
                offset = idx + pass_idx - 1 if rotate_checker else 0
                cid = _pick_checker(
                    slot_id, explicit=checker_slot_id, discovery=discovery, offset=offset
                )
                seen_checkers.add(cid)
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
            if rotate_checker and not checker_slot_id and len(all_ready) > 1 and not variant_specs:
                _append_checker_rotation_jobs(jobs, discovery, seen_checkers, pass_idx, case)
    return jobs
