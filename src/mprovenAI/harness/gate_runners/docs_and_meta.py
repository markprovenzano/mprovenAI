"""Domain-term, handoff, source-of-truth, metadata, and skill-contract runners."""

import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.gate_runners.scope_and_text import (
    _run_sample_cases,
    resolve_scope_paths,
)
from mprovenAI.harness.harness import run_step
from mprovenAI.harness.skills import (
    SKILLS_CATALOG_PATH,
    find_uncataloged_skill_files,
    load_skills_catalog_with_errors,
    validate_inline_skill_entry,
    validate_skill_contract_file,
)
from mprovenAI.harness.validate import validate_ledger_state, validate_step_decision

SKIP_TERMS = {
    "GLOSSARY.md",
    "PLAN.md",
    "README.md",
    "HANDOFF.md",
    "main",
    "handoff_summary",
    "state_of_union_card",
    "compact_ledger_delta",
    "Gates catalog",
    "Choice catalog",
    "Failure catalog",
    "Principles catalog",
    "Tools catalog",
    "Secrets catalog",
    "Catalog meta-description",
}


MAX_DOMAIN_TERM_WORDS = 4


GENERIC_TITLES = {"next item", "next slice", "wip", "update", "fix"}


REQUIRED_SECTIONS = [
    "## Summary",
    "## Files Changed",
    "## Architecture & Framing Check",
    "## Verified vs. Pending Checks",
]


REQUIRED_HANDOFF_MARKERS = [
    "Current repository state",
    "Checks",
    "Fresh-session starter",
    "python -m mprovenAI.harness.run_gates",
    "pre-commit run --all-files",
    "verified",
    "pending",
]


def handoff_presence_gate(delta: dict[str, Any]) -> bool:
    """Return True if the delta contains a non-empty handoff_summary."""
    summary = delta.get("handoff_summary", "")
    return bool(summary and str(summary).strip())


def domain_term_check(paths: list[Path], glossary_path: Path) -> list[str]:
    """Flag bolded domain-term candidates that lack a definition in GLOSSARY.md."""
    if not glossary_path.exists():
        return ["GLOSSARY.md missing"]
    glossary = glossary_path.read_text(encoding="utf-8")
    defined = set(re.findall(r"\*\*([^*]+)\*\*", glossary))
    hits: list[str] = []
    for path in paths:
        if not path.exists() or path.resolve() == glossary_path.resolve():
            continue
        text = path.read_text(encoding="utf-8")
        candidates = set(re.findall(r"\*\*([^*]+)\*\*", text))
        for term in candidates:
            if term in SKIP_TERMS:
                continue
            if term not in defined and len(term.split()) <= MAX_DOMAIN_TERM_WORDS:
                hits.append(f"{path}: {term}")
    return hits


def source_of_truth_drift_check(delta: dict[str, Any]) -> bool:
    """Return True (hit) when a domain or architecture change omits a source-of-truth update."""
    changes_domain = delta.get("new_domain_term") or delta.get("architecture_change")
    updated = delta.get("source_of_truth_updated")
    return bool(changes_domain) and not bool(updated)


def same_commit_source_of_truth_check(changed_files: list[str]) -> bool:
    """Return True (hit) when a new file lands without a source-of-truth update."""
    new_indicators = [f for f in changed_files if f.startswith("new:") or "/new_" in f]
    updates_sot = any(
        f in {"PLAN.md", "GLOSSARY.md", "docs/architecture.md"} or f.startswith("catalogs/")
        for f in changed_files
    )
    return bool(new_indicators) and not updates_sot


def pr_metadata_check(title: str, body: str) -> bool:
    """Return True (hit) when a title is generic or a required section is missing."""
    if title.strip().lower() in GENERIC_TITLES:
        return True
    return any(section not in body for section in REQUIRED_SECTIONS)


def handoff_check(handoff_text: str) -> bool:
    """Return True (hit) when a handoff is missing a required section or marker."""
    lower = handoff_text.lower()
    return any(marker.lower() not in lower for marker in REQUIRED_HANDOFF_MARKERS)


def check_real_handoff_file(handoff_path: Path = Path("HANDOFF.md")) -> bool:
    """Return True when the repository HANDOFF.md file misses required cold-start markers."""
    if not handoff_path.exists():
        print(f"HIT real_handoff_check: {handoff_path} missing")
        return True
    text = handoff_path.read_text(encoding="utf-8")
    if handoff_check(text):
        print(f"HIT real_handoff_check: {handoff_path} missing required markers")
        return True
    print(f"PASS real_handoff_check ({handoff_path})")
    return False


def _has_active_core_and_step(entries: Sequence[Mapping[str, Any]]) -> bool:
    """Return True when active entries include at least one core skill and one step skill."""
    has_core = any(entry["is_core"] for entry in entries)
    has_step = any(not entry["is_core"] for entry in entries)
    return has_core and has_step


def check_skill_contracts(
    catalog_path: Path = SKILLS_CATALOG_PATH,
    base_dir: Path = Path("."),
) -> bool:
    """Validate every active inline and file-backed skill contract in ``catalogs/skills.json``."""
    entries, catalog_errors = load_skills_catalog_with_errors(catalog_path)
    if catalog_errors:
        print(f"HIT skill_contracts_check: {catalog_errors}")
        return True

    active_entries = [entry for entry in entries if entry.get("status", "active") == "active"]
    if not _has_active_core_and_step(active_entries):
        print("HIT skill_contracts_check: catalog requires active core and step skill entries")
        return True

    hits_found = False
    for entry in active_entries:
        raw_path = entry.get("file_path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            errors = validate_inline_skill_entry(entry, base_dir=base_dir)
            label = f"catalog:{entry['skill_id']}"
        else:
            skill_path = base_dir / raw_path
            errors = validate_skill_contract_file(
                skill_path,
                require_step_metadata=not entry["is_core"],
                catalog_path=catalog_path,
            )
            label = str(skill_path)
        if errors:
            print(f"HIT skill_contracts_check ({label}): {errors}")
            hits_found = True
        else:
            print(f"PASS skill_contracts_check ({label})")

    orphans = find_uncataloged_skill_files(catalog_path=catalog_path, base_dir=base_dir)
    if orphans:
        print(f"HIT skill_contracts_check (uncataloged files): {orphans}")
        hits_found = True
    return hits_found


def _run_handoff_presence_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify real harness delta output carries a populated handoff_summary and valid schema."""
    hits_found = False
    with tempfile.TemporaryDirectory() as tmp_dir:
        result = run_step(ledger_path=Path(tmp_dir) / "current.json")
    delta = result.get("delta", {})
    skills = result.get("skills", [])
    delta_errors = validate_step_decision(delta)
    ledger_errors = validate_ledger_state(result.get("state"))
    if (
        result.get("status") == "committed"
        and "init-microstep" in skills
        and handoff_presence_gate(delta)
        and not delta_errors
        and not ledger_errors
    ):
        print("PASS handoff_presence_gate (real delta + skill + schema)")
    else:
        print(
            "HIT handoff_presence_gate: "
            f"status={result.get('status')} skills={skills} "
            f"delta_errors={delta_errors} ledger_errors={ledger_errors}"
        )
        hits_found = True

    if handoff_presence_gate({"handoff_summary": ""}):
        print("HIT handoff_presence_gate: empty summary accepted")
        hits_found = True
    else:
        print("PASS handoff_presence_gate (rejects empty)")
    return hits_found


def _run_domain_term_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run domain-term verification over paths resolved from the gate's target_scope."""
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    glossary_ref = gate.get("glossary_path", "GLOSSARY.md")
    glossary_path = base_dir / (
        glossary_ref if isinstance(glossary_ref, str) and glossary_ref.strip() else "GLOSSARY.md"
    )
    hits = domain_term_check(paths, glossary_path)
    if hits:
        print(f"HIT domain_term_check: {hits}")
        return True
    print("PASS domain_term_check")
    return False


def _run_source_of_truth_drift_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for source_of_truth_drift_check."""
    return _run_sample_cases(
        "source_of_truth_drift_check",
        source_of_truth_drift_check,
        [("clean", {"new_domain_term": True, "source_of_truth_updated": True})],
        [("missing update", {"architecture_change": True})],
    )


def _run_same_commit_sot_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for same_commit_source_of_truth_check."""
    return _run_sample_cases(
        "same_commit_source_of_truth_check",
        same_commit_source_of_truth_check,
        [
            ("clean glossary", ["new:skills/new-step.md", "GLOSSARY.md"]),
            (
                "clean architecture",
                ["new:src/mprovenAI/harness/new_gate.py", "docs/architecture.md"],
            ),
        ],
        [("missing update", ["new:src/mprovenAI/harness/new_gate.py"])],
    )


def _run_pr_metadata_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for pr_metadata_check."""
    return _run_sample_cases(
        "pr_metadata_check",
        lambda item: pr_metadata_check(item[0], item[1]),
        [("clean", ("Refactor execution to be data-driven", "\n".join(REQUIRED_SECTIONS)))],
        [("generic or incomplete", ("next item", "## Summary"))],
    )


def _run_handoff_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run real HANDOFF.md check and sample verification for handoff_check."""
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    target_path = paths[0] if paths else base_dir / "HANDOFF.md"
    real_hit = check_real_handoff_file(target_path)
    sample_hit = _run_sample_cases(
        "handoff_check",
        handoff_check,
        [("clean", "\n".join(REQUIRED_HANDOFF_MARKERS))],
        [("incomplete", "Current repository state\nChecks")],
    )
    return real_hit or sample_hit


def _run_skill_contracts_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Validate skill contracts resolved from the catalog declared on the gate."""
    catalog_ref = gate.get("catalog_ref", str(SKILLS_CATALOG_PATH))
    catalog_path = base_dir / (
        catalog_ref
        if isinstance(catalog_ref, str) and catalog_ref.strip()
        else str(SKILLS_CATALOG_PATH)
    )
    return check_skill_contracts(catalog_path=catalog_path, base_dir=base_dir)
