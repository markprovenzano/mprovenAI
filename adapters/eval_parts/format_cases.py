"""Read-only format/tool eval case builders and least-sampled-first dimension ranking."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.model_check_parts.skill_injection import format_skill_contract_block
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .coverage import CoverageSnapshot
from .runtime_policy import CoverageTargetingPolicy, load_coverage_targeting_policy

DEFAULT_INPUT_FORMATS_CATALOG_PATH = Path("catalogs/input_formats.json")
DEFAULT_OUTPUT_FORMATS_CATALOG_PATH = Path("catalogs/output_formats.json")
DEFAULT_TOOLS_CATALOG_PATH = Path("catalogs/tools.json")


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
            {
                "case_id": f"input_format:{fmt_id}",
                "kind": "input_format",
                "role_id": None,
                "skill_id": None,
                "tool_id": None,
                "input_format_id": fmt_id,
                "output_format_id": "compact_ledger_delta",
                "delegation_tier": None,
                "step_name": f"eval_input_format_{fmt_id}",
                "prompt": (
                    f"Consume input projection format {fmt_id} ({serial}) carrying fields "
                    f"[{fields}] and emit one compact JSON handoff object with keys summary, "
                    "status, and next_action strictly within the projected slice."
                ),
                "input_text": f"Input format {fmt_id}: {desc} Allowed fields: {fields}.",
                "checker_prompt": (
                    f"Verify the draft honors input format {fmt_id} boundaries and emits "
                    "compact affirmative JSON fields grounded in the slice."
                ),
            }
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
            {
                "case_id": f"output_format:{fmt_id}",
                "kind": "output_format",
                "role_id": None,
                "skill_id": None,
                "tool_id": None,
                "input_format_id": "minimal_ledger_slice",
                "output_format_id": fmt_id,
                "delegation_tier": None,
                "step_name": f"eval_output_format_{fmt_id}",
                "prompt": (
                    f"Emit one strict JSON object conforming to output format {fmt_id} "
                    f"({fmt_type} for {recipient}) with compact affirmative fields and no prose."
                ),
                "input_text": f"Output format {fmt_id}: {desc}",
                "checker_prompt": (
                    f"Verify the draft complies cleanly with output format {fmt_id} "
                    f"({fmt_type}) for recipient {recipient}."
                ),
            }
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
            {
                "case_id": f"tool:{tool_id}",
                "kind": "tool",
                "role_id": None,
                "skill_id": None,
                "tool_id": tool_id,
                "input_format_id": "minimal_ledger_slice",
                "output_format_id": "compact_ledger_delta",
                "delegation_tier": str(entry.get("delegation_tier") or "").strip() or None,
                "step_name": f"eval_tool_{tool_id.replace('-', '_')}",
                "prompt": (
                    f"Plan one safe invocation of cataloged tool {tool_id} ({category}, "
                    f"{mutability}). Emit one compact JSON object with keys tool_id, arguments, "
                    "and expected_check grounded strictly in the tool contract."
                ),
                "input_text": f"Tool {tool_id} ({category}, {mutability}): {desc}",
                "checker_prompt": (
                    f"Verify the draft proposes a valid, safe invocation of tool {tool_id} "
                    "matching its catalog contract."
                ),
            }
        )
    return cases


def _case_dimension_and_id(case: Mapping[str, Any]) -> tuple[str, str]:
    kind = str(case.get("kind") or "").strip()
    if kind == "role" and (rid := str(case.get("role_id") or "").strip()):
        return "roles", rid
    if kind == "skill" and (sid := str(case.get("skill_id") or "").strip()):
        return "skills", sid
    if kind == "tool" and (tid := str(case.get("tool_id") or "").strip()):
        return "tools", tid
    if kind == "input_format" and (fid := str(case.get("input_format_id") or "").strip()):
        return "input_formats", fid
    if kind == "output_format" and (fid := str(case.get("output_format_id") or "").strip()):
        return "output_formats", fid
    return "other", str(case.get("case_id") or "").strip()


def rank_catalog_cases_by_coverage(
    cases: Sequence[Mapping[str, Any]],
    *,
    coverage: CoverageSnapshot | None,
    targeting_mode: str = "uniform",
    policy: CoverageTargetingPolicy | None = None,
) -> list[dict[str, Any]]:
    """Order dimension cases least-sampled-first in coverage mode, benching heavy items."""
    items = [dict(c) for c in cases]
    if targeting_mode != "coverage" or coverage is None or not coverage.has_history:
        return items
    pol = policy or load_coverage_targeting_policy()
    scored: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    for idx, case in enumerate(items):
        dim, item_id = _case_dimension_and_id(case)
        samples = coverage.dimension_sample_count(dim, item_id) if dim != "other" else 0
        weak = coverage.dimension_needs_calibration(dim, item_id, pol) if dim != "other" else False
        benched = int(samples >= pol.proven_min_samples and not weak)
        # Least-sampled first (0-sample at front); break ties by weakness then original order.
        scored.append(((benched, samples, 0 if weak else 1, idx), case))
    scored.sort(key=lambda pair: pair[0])
    return [case for _key, case in scored]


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
    """Build and coverage-rank per-dimension case buckets for role/skill/format sweeps."""
    raw_groups: list[list[dict[str, Any]]] = []
    if include_roles:
        raw_groups.append(build_role_cases(load_mapping_fn(roles_catalog, roles_catalog_path)))
    if include_skills:
        raw_groups.append(build_skill_cases(load_mapping_fn(skills_catalog, skills_catalog_path)))
    if include_formats:
        raw_groups.extend(
            [
                build_input_format_cases(input_formats_catalog),
                build_output_format_cases(output_formats_catalog),
                build_tool_cases(tools_catalog),
            ]
        )
    return [
        rank_catalog_cases_by_coverage(group, coverage=coverage, targeting_mode=targeting_mode)
        for group in raw_groups
        if group
    ]


__all__ = [
    "DEFAULT_INPUT_FORMATS_CATALOG_PATH",
    "DEFAULT_OUTPUT_FORMATS_CATALOG_PATH",
    "DEFAULT_TOOLS_CATALOG_PATH",
    "build_input_format_cases",
    "build_output_format_cases",
    "build_role_cases",
    "build_skill_cases",
    "build_tool_cases",
    "collect_dimension_buckets",
    "rank_catalog_cases_by_coverage",
]
