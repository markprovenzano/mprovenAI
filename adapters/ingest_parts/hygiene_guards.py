"""Zero-token deterministic safety, mutability, naming, and contract hygiene guards."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

REDUNDANT_ID_PREFIXES: dict[str, tuple[str, ...]] = {
    "tools": ("tool-", "tool_"),
    "skills": ("skill-", "skill_"),
    "roles": ("role-", "role_"),
    "models": ("model-", "model_"),
}

_BOILERPLATE_EXIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*verifiable\s+condition\s+confirming\b", re.IGNORECASE),
    re.compile(r"^\s*condition\s+confirming\b", re.IGNORECASE),
    re.compile(r"^\s*(?:todo|tbd|placeholder|insert\s+exit\s+condition)\b", re.IGNORECASE),
    re.compile(r"\.\.\.\s*$"),
)


def check_mutability_safety(entity_type: str, entry: Mapping[str, Any]) -> list[dict[str, str]]:
    """Enforce ``mutable`` tools keep ``cacheable=false`` and ``requires_confirmation=true``."""
    if entity_type != "tools":
        return []
    mutability = str(entry.get("mutability") or "").strip().lower()
    if mutability != "mutable":
        return []
    findings: list[dict[str, str]] = []
    if entry.get("cacheable") is True:
        findings.append(
            {
                "code": "mutable_tool_cacheable",
                "field": "cacheable",
                "message": (
                    "Tool with mutability='mutable' requires cacheable=false so state-changing "
                    "invocations stay uncached."
                ),
                "suggested_fix": "Set cacheable to false.",
            }
        )
    if entry.get("requires_confirmation") is False:
        findings.append(
            {
                "code": "mutable_tool_confirmation",
                "field": "requires_confirmation",
                "message": (
                    "Tool with mutability='mutable' requires requires_confirmation=true ahead of "
                    "state mutation."
                ),
                "suggested_fix": "Set requires_confirmation to true.",
            }
        )
    return findings


def check_naming_hygiene(
    entity_type: str, entry: Mapping[str, Any], *, id_field: str
) -> list[dict[str, str]]:
    """Reject redundant entity-type ID prefixes such as ``tool-``, ``skill-``, ``role-``."""
    raw_id = entry.get(id_field)
    if not isinstance(raw_id, str) or not raw_id.strip():
        return []
    clean_id = raw_id.strip()
    lowered = clean_id.lower()
    for prefix in REDUNDANT_ID_PREFIXES.get(entity_type, ()):
        if lowered.startswith(prefix) and len(clean_id) > len(prefix):
            suggested = clean_id[len(prefix) :]
            return [
                {
                    "code": "redundant_entity_prefix",
                    "field": id_field,
                    "message": (
                        f"Identifier {clean_id!r} carries redundant entity prefix {prefix!r}; "
                        f"use a concise slug such as {suggested!r}."
                    ),
                    "suggested_fix": f"Rename {id_field} to {suggested!r}.",
                }
            ]
    return []


def check_contract_hygiene(entity_type: str, entry: Mapping[str, Any]) -> list[dict[str, str]]:
    """Reject boilerplate placeholder exit conditions on skills and contracts."""
    if entity_type != "skills":
        return []
    raw_exit = entry.get("exit_condition")
    if not isinstance(raw_exit, str):
        return []
    cleaned = raw_exit.strip()
    if not cleaned:
        return []
    if any(pattern.search(cleaned) for pattern in _BOILERPLATE_EXIT_PATTERNS):
        return [
            {
                "code": "boilerplate_exit_condition",
                "field": "exit_condition",
                "message": (
                    f"Skill exit_condition {cleaned!r} uses boilerplate placeholder phrasing; "
                    "specify a concrete verifiable completion criterion."
                ),
                "suggested_fix": "Write a concrete, measurable exit_condition for this skill.",
            }
        ]
    return []


def evaluate_entry_hygiene_guards(
    entity_type: str,
    entry: Mapping[str, Any],
    *,
    id_field: str,
) -> list[dict[str, str]]:
    """Run all zero-token deterministic ingest hygiene invariants on one candidate entry."""
    return [
        *check_mutability_safety(entity_type, entry),
        *check_naming_hygiene(entity_type, entry, id_field=id_field),
        *check_contract_hygiene(entity_type, entry),
    ]


__all__ = [
    "REDUNDANT_ID_PREFIXES",
    "check_contract_hygiene",
    "check_mutability_safety",
    "check_naming_hygiene",
    "evaluate_entry_hygiene_guards",
]
