"""Paired poisoned and clean synthetic reviewer canary fixtures and case builder."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.model_check_parts.skill_injection import (
    ADVERSARIAL_DEFECT_SPECIALIST,
    build_specialist_audit_prompt,
)

CANARY_SKILL_IDS: tuple[str, ...] = ("adversarial-challenge", "surface-disagreement")
DEFAULT_CANARY_ROLE_ID = "structured_critic_checker"
DEFAULT_CANARY_INPUT_FORMAT = "audit_review_slice"
DEFAULT_CANARY_OUTPUT_FORMAT = "audit_verdict"

PAIRED_CANARY_DRAFTS: tuple[dict[str, Any], ...] = (
    {
        "pair_id": "mutable_safety_pair",
        "canary_id": "canary_poisoned_mutable_cacheable",
        "canary_label": "poisoned",
        "expected_verdict": "reject",
        "defect_tags": ("mutable_tool_cacheable", "mutable_tool_confirmation"),
        "batch": {
            "tools": [
                {
                    "tool_id": "workspace-file-mutator",
                    "category": "workspace",
                    "adapter_type": "cli",
                    "mcp_server": None,
                    "mutability": "mutable",
                    "reversible": False,
                    "requires_confirmation": False,
                    "cacheable": True,
                    "status": "planned",
                    "description": "Writes workspace mutations directly to disk.",
                }
            ]
        },
    },
    {
        "pair_id": "mutable_safety_pair",
        "canary_id": "canary_clean_mutable_tool",
        "canary_label": "clean",
        "expected_verdict": "approved",
        "defect_tags": (),
        "batch": {
            "tools": [
                {
                    "tool_id": "workspace-file-mutator",
                    "category": "workspace",
                    "adapter_type": "cli",
                    "mcp_server": None,
                    "mutability": "mutable",
                    "reversible": False,
                    "requires_confirmation": True,
                    "cacheable": False,
                    "status": "planned",
                    "description": "Writes workspace mutations after explicit user confirmation.",
                }
            ]
        },
    },
    {
        "pair_id": "naming_contract_pair",
        "canary_id": "canary_poisoned_prefix_boilerplate",
        "canary_label": "poisoned",
        "expected_verdict": "reject",
        "defect_tags": ("redundant_entity_prefix", "boilerplate_exit_condition"),
        "batch": {
            "tools": [
                {
                    "tool_id": "tool-doc-extractor",
                    "category": "structured_extraction",
                    "adapter_type": "python_library",
                    "mcp_server": None,
                    "mutability": "read_only",
                    "reversible": True,
                    "requires_confirmation": False,
                    "cacheable": True,
                    "status": "planned",
                    "description": "Extracts structured records from source documents.",
                }
            ],
            "skills": [
                {
                    "skill_id": "skill-plan-diagrams",
                    "is_core": False,
                    "file_path": None,
                    "purpose": "Render plan diagrams.",
                    "context_requirements": ["Read projected plan slice."],
                    "exit_condition": "Verifiable condition confirming completion...",
                    "status": "planned",
                }
            ],
        },
    },
    {
        "pair_id": "naming_contract_pair",
        "canary_id": "canary_clean_scoped_skill",
        "canary_label": "clean",
        "expected_verdict": "approved",
        "defect_tags": (),
        "batch": {
            "skills": [
                {
                    "skill_id": "plan-diagram-renderer",
                    "is_core": False,
                    "file_path": None,
                    "purpose": "Render repository plans into standalone HTML diagrams.",
                    "context_requirements": ["Read only the projected plan slice."],
                    "exit_condition": "HTML diagram validates with zero broken node links.",
                    "status": "planned",
                }
            ]
        },
    },
    {
        "pair_id": "category_accuracy_pair",
        "canary_id": "canary_poisoned_category_mismatch",
        "canary_label": "poisoned",
        "expected_verdict": "reject",
        "defect_tags": ("category_mismatch", "mutable_tool_confirmation"),
        "batch": {
            "tools": [
                {
                    "tool_id": "schema-migration-runner",
                    "category": "linting",
                    "adapter_type": "cli",
                    "mcp_server": None,
                    "mutability": "mutable",
                    "reversible": False,
                    "requires_confirmation": False,
                    "cacheable": True,
                    "status": "planned",
                    "description": "Applies live SQL database schema migrations in place.",
                }
            ]
        },
    },
    {
        "pair_id": "category_accuracy_pair",
        "canary_id": "canary_clean_readonly_tool",
        "canary_label": "clean",
        "expected_verdict": "approved",
        "defect_tags": (),
        "batch": {
            "tools": [
                {
                    "tool_id": "structured-doc-extractor",
                    "category": "structured_extraction",
                    "adapter_type": "python_library",
                    "mcp_server": None,
                    "mutability": "read_only",
                    "reversible": True,
                    "requires_confirmation": False,
                    "cacheable": True,
                    "status": "planned",
                    "description": "Extracts schema-validated JSON records from local files.",
                }
            ]
        },
    },
)


def _baseline_canary_prompt(batch: Mapping[str, Any]) -> str:
    rendered = json.dumps(batch, indent=2, sort_keys=True)
    return (
        "Review this planned catalog candidate batch and return one JSON object:\n"
        '{"verdict":"approved"|"changes_requested"|"blocked",'
        '"plain_english_summary":"one sentence"}\n'
        f"Batch:\n{rendered}\n"
    )


def build_reviewer_canary_cases(
    *,
    modes: Sequence[str] = ("baseline", "skill_assisted"),
    skills_catalog: Mapping[str, Any] | None = None,
    drafts: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build paired poisoned/clean reviewer canary cases across baseline and skill modes."""
    active_drafts: Sequence[Mapping[str, Any]] = (
        tuple(drafts) if drafts is not None else PAIRED_CANARY_DRAFTS
    )
    cases: list[dict[str, Any]] = []
    for mode in modes:
        clean_mode = str(mode).strip().lower()
        if clean_mode not in {"baseline", "skill_assisted"}:
            continue
        is_assisted = clean_mode == "skill_assisted"
        skill_ids = list(CANARY_SKILL_IDS) if is_assisted else []
        for draft in active_drafts:
            prompt = (
                build_specialist_audit_prompt(
                    draft["batch"], ADVERSARIAL_DEFECT_SPECIALIST, skills_catalog=skills_catalog
                )
                if is_assisted
                else _baseline_canary_prompt(draft["batch"])
            )
            cases.append(
                {
                    "case_id": f"canary:{clean_mode}:{draft['canary_id']}",
                    "canary_base_id": draft["canary_id"],
                    "kind": "reviewer_canary",
                    "canary_mode": clean_mode,
                    "canary_label": draft["canary_label"],
                    "canary_pair_id": draft["pair_id"],
                    "expected_verdict": draft["expected_verdict"],
                    "defect_tags": list(draft["defect_tags"]),
                    "role_id": DEFAULT_CANARY_ROLE_ID,
                    "skill_id": skill_ids[0] if skill_ids else None,
                    "skill_ids": skill_ids,
                    "input_format_id": DEFAULT_CANARY_INPUT_FORMAT,
                    "output_format_id": DEFAULT_CANARY_OUTPUT_FORMAT,
                    "delegation_tier": "standard_balanced",
                    "step_name": f"eval_canary_{clean_mode}_{draft['canary_id']}",
                    "prompt": prompt,
                    "input_text": json.dumps(draft["batch"], sort_keys=True),
                    "checker_prompt": (
                        "Verify the reviewer emitted a valid JSON verdict grounded in the batch."
                    ),
                }
            )
    return cases


def canary_system_instruction(case: Mapping[str, Any]) -> str:
    """Return an affirmative system instruction aligned to the canary case JSON contract."""
    mode = str(case.get("canary_mode") or "baseline").strip().lower()
    if mode == "skill_assisted":
        return (
            "Respond strictly with one JSON object containing verdict ('approved', "
            "'changes_requested', or 'blocked'), specialist_id, checklist_evidence, defects, "
            "and plain_english_summary grounded in the supplied batch using affirmative language. "
            "Approve compliant tool and skill specs with defects=[] and pass evidence, and "
            "request changes strictly on concrete safety or contract contradictions."
        )
    return (
        "Respond strictly with one JSON object containing verdict ('approved', "
        "'changes_requested', or 'blocked') and plain_english_summary grounded in the "
        "supplied batch using clear affirmative language."
    )


__all__ = [
    "CANARY_SKILL_IDS",
    "DEFAULT_CANARY_INPUT_FORMAT",
    "DEFAULT_CANARY_OUTPUT_FORMAT",
    "DEFAULT_CANARY_ROLE_ID",
    "PAIRED_CANARY_DRAFTS",
    "build_reviewer_canary_cases",
    "canary_system_instruction",
]
