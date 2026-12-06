"""Shared entry point for running deterministic gates.

Used by local runs and by GitHub Actions so the same checks run in both places.
"""

import json
import re
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from harness.gates import (
    build_gate_ratchet_record,
    conversation_history_hits,
    evaluate_gate_ratchet,
    gate_ratchet_check,
    negative_framing_detector,
    stateful_drift_detector,
)
from harness.harness import run_step
from harness.skills import SKILLS_DIR, validate_skill_contract_file
from harness.validate import (
    load_schema,
    validate_ledger_state,
    validate_payload,
    validate_step_decision,
)

SOURCE_FILES = (
    [
        Path("PLAN.md"),
        Path("GLOSSARY.md"),
        Path("HANDOFF.md"),
        Path("docs/architecture.md"),
    ]
    + sorted(Path("docs/adr").glob("*.md"))
    + sorted(Path("skills/core").glob("*.md"))
    + sorted(Path("skills").glob("*.md"))
)

HARNESS_FILES = [
    Path("harness/reflect_readme.py"),
    Path("harness/run_gates.py"),
    Path("harness/harness.py"),
    Path("harness/gates.py"),
    Path("harness/validate.py"),
    Path("harness/skills.py"),
]

DUMMY_FRAGMENTS = [
    r"sample_delta\s*=",
    r"handoff_summary\"\s*,\s*\"sample\"",
    r"Milestone\s+0\s+in\s+progress",
]

SKIP_TERMS = {
    "GLOSSARY.md",
    "PLAN.md",
    "README.md",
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


def handoff_presence_gate(delta: dict) -> bool:
    """Return True if the delta contains a non-empty handoff_summary."""
    summary = delta.get("handoff_summary", "")
    return bool(summary and str(summary).strip())


def anti_hardcoding_gate(paths: list[Path]) -> list[str]:
    """Flag hardcoded dummy deltas or fixed milestone assumptions in harness files."""
    hits = []
    for path in paths:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for frag in DUMMY_FRAGMENTS:
            if re.search(frag, text):
                hits.append(f"{path}: matched pattern")
    return hits


def domain_term_check(paths: list[Path], glossary_path: Path) -> list[str]:
    """Flag bolded domain-term candidates that lack a definition in GLOSSARY.md.

    Only bolded headers (**Term**) are considered. Ordinary English words,
    file names, catalog section names, and short identifiers are left undefined.
    """
    if not glossary_path.exists():
        return ["GLOSSARY.md missing"]
    glossary = glossary_path.read_text(encoding="utf-8")
    defined = set(re.findall(r"\*\*([^*]+)\*\*", glossary))
    hits = []
    for path in paths:
        if not path.exists() or path == glossary_path:
            continue
        text = path.read_text(encoding="utf-8")
        candidates = set(re.findall(r"\*\*([^*]+)\*\*", text))
        for term in candidates:
            if term in SKIP_TERMS:
                continue
            if term not in defined and len(term.split()) <= MAX_DOMAIN_TERM_WORDS:
                hits.append(f"{path}: {term}")
    return hits


def conversation_history_check(text: str) -> list[str]:
    """Flag raw conversation-history markers in a projected context or prompt."""
    return conversation_history_hits(text)


def source_of_truth_drift_check(delta: dict) -> bool:
    """Return True (hit) when a proposed update changes domain language or architecture
    without a matching source-of-truth update flag.
    """
    changes_domain = delta.get("new_domain_term") or delta.get("architecture_change")
    updated = delta.get("source_of_truth_updated")
    return bool(changes_domain) and not bool(updated)


def same_commit_source_of_truth_check(changed_files: list[str]) -> bool:
    """Return True (hit) when a change introduces a new domain term or planned file
    without a same-commit update to PLAN.md or GLOSSARY.md.

    Ordinary edits to existing files do not trigger the check. A new file is
    indicated by a path that is not already present in the repository root list
    passed by the caller; for sample cases the caller marks new paths explicitly.
    """
    new_indicators = [f for f in changed_files if f.startswith("new:") or "/new_" in f]
    updates_sot = "PLAN.md" in changed_files or "GLOSSARY.md" in changed_files
    return bool(new_indicators) and not updates_sot


def check_source_files() -> bool:
    """Return True if any source file has framing or drift hits."""
    hits_found = False
    for path in SOURCE_FILES:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        framing = negative_framing_detector(text)
        drift = stateful_drift_detector(text)
        if framing or drift:
            print(f"HIT {path}: framing={framing} drift={drift}")
            hits_found = True
        else:
            print(f"PASS {path}")
    return hits_found


def check_handoff_delta() -> bool:
    """Return True if the real harness step or empty delta fails deterministic checks."""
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

    empty_delta = {"handoff_summary": ""}
    if handoff_presence_gate(empty_delta):
        print("HIT handoff_presence_gate: empty summary accepted")
        hits_found = True
    else:
        print("PASS handoff_presence_gate (rejects empty)")
    return hits_found


def check_anti_hardcoding() -> bool:
    """Return True if anti-hardcoding hits are found."""
    hardcode_hits = anti_hardcoding_gate(HARNESS_FILES)
    if hardcode_hits:
        print(f"HIT anti_hardcoding_gate: {hardcode_hits}")
        return True
    print("PASS anti_hardcoding_gate")
    return False


def check_domain_terms() -> bool:
    """Return True if domain-term hits are found."""
    domain_hits = domain_term_check(SOURCE_FILES, Path("GLOSSARY.md"))
    if domain_hits:
        print(f"HIT domain_term_check: {domain_hits}")
        return True
    print("PASS domain_term_check")
    return False


def check_conversation_history_sample_cases() -> bool:
    """Return True if a history example fails."""
    clean = "Step: init. Phase: INIT."
    dirty = "Step: init. Phase: INIT. conversation history: user said hello"
    hits_found = False
    if conversation_history_check(clean):
        print("HIT conversation_history_check: clean context flagged")
        hits_found = True
    else:
        print("PASS conversation_history_check (clean)")
    if not conversation_history_check(dirty):
        print("HIT conversation_history_check: dirty context not flagged")
        hits_found = True
    else:
        print("PASS conversation_history_check (rejects history)")
    return hits_found


def check_source_of_truth_drift_sample_cases() -> bool:
    """Return True if a drift example fails."""
    clean = {"new_domain_term": True, "source_of_truth_updated": True}
    dirty = {"architecture_change": True}
    hits_found = False
    if source_of_truth_drift_check(clean):
        print("HIT source_of_truth_drift_check: clean delta flagged")
        hits_found = True
    else:
        print("PASS source_of_truth_drift_check (clean)")
    if not source_of_truth_drift_check(dirty):
        print("HIT source_of_truth_drift_check: dirty delta not flagged")
        hits_found = True
    else:
        print("PASS source_of_truth_drift_check (rejects missing update)")
    return hits_found


def check_same_commit_source_of_truth_sample_cases() -> bool:
    """Return True if a same-commit source-of-truth example fails."""
    clean = ["new:skills/core/new.md", "GLOSSARY.md"]
    dirty = ["new:harness/new_gate.py"]
    hits_found = False
    if same_commit_source_of_truth_check(clean):
        print("HIT same_commit_source_of_truth_check: clean set flagged")
        hits_found = True
    else:
        print("PASS same_commit_source_of_truth_check (clean)")
    if not same_commit_source_of_truth_check(dirty):
        print("HIT same_commit_source_of_truth_check: dirty set not flagged")
        hits_found = True
    else:
        print("PASS same_commit_source_of_truth_check (rejects missing update)")
    return hits_found


GENERIC_TITLES = {"next item", "next slice", "wip", "update", "fix"}
REQUIRED_SECTIONS = [
    "## Summary",
    "## Files Changed",
    "## Architecture & Framing Check",
    "## Verified vs. Pending Checks",
]


def pr_metadata_check(title: str, body: str) -> bool:
    """Return True (hit) when a title is generic or a required section is missing."""
    if title.strip().lower() in GENERIC_TITLES:
        return True
    return any(section not in body for section in REQUIRED_SECTIONS)


def check_pr_metadata_sample_cases() -> bool:
    """Return True if a PR metadata example fails."""
    clean_title = "Add Choice catalog as data"
    clean_body = "\n".join(REQUIRED_SECTIONS)
    dirty_title = "next item"
    dirty_body = "## Summary"
    hits_found = False
    if pr_metadata_check(clean_title, clean_body):
        print("HIT pr_metadata_check: clean title/body flagged")
        hits_found = True
    else:
        print("PASS pr_metadata_check (clean)")
    if not pr_metadata_check(dirty_title, dirty_body):
        print("HIT pr_metadata_check: dirty title/body not flagged")
        hits_found = True
    else:
        print("PASS pr_metadata_check (rejects generic or incomplete)")
    return hits_found


HISTORY_PAYLOAD_KEYS = {"conversation_history", "messages", "transcript", "chat_log"}


def projected_prompt_history_check(payload: dict) -> bool:
    """Return True (hit) when a projected prompt payload carries raw history keys or text."""
    for key in HISTORY_PAYLOAD_KEYS:
        if key in payload:
            return True
    context = " ".join([str(payload.get("context", "")), str(payload.get("system_prompt", ""))])
    return any(
        marker in context.lower()
        for marker in ["conversation history", "previous turns", "chat log"]
    )


def check_projected_prompt_history_sample_cases() -> bool:
    """Return True if a projected-prompt history example fails."""
    clean = {"system_prompt": "Step: init. Phase: INIT.", "context": "ledger slice"}
    dirty = {"context": "ledger slice", "conversation_history": ["user: hi"]}
    hits_found = False
    if projected_prompt_history_check(clean):
        print("HIT projected_prompt_history_check: clean payload flagged")
        hits_found = True
    else:
        print("PASS projected_prompt_history_check (clean)")
    if not projected_prompt_history_check(dirty):
        print("HIT projected_prompt_history_check: dirty payload not flagged")
        hits_found = True
    else:
        print("PASS projected_prompt_history_check (rejects history)")
    return hits_found


REQUIRED_HANDOFF_MARKERS = [
    "Current repository state",
    "Checks",
    "Fresh-session starter",
    "python -m harness.run_gates",
    "pre-commit run --all-files",
    "verified",
    "pending",
]


def handoff_check(handoff_text: str) -> bool:
    """Return True (hit) when a handoff is missing a required section or marker."""
    lower = handoff_text.lower()
    return any(marker.lower() not in lower for marker in REQUIRED_HANDOFF_MARKERS)


def check_handoff_sample_cases() -> bool:
    """Return True if a handoff example fails."""
    clean = "\n".join(REQUIRED_HANDOFF_MARKERS)
    dirty = "Current repository state\nChecks"
    hits_found = False
    if handoff_check(clean):
        print("HIT handoff_check: clean handoff flagged")
        hits_found = True
    else:
        print("PASS handoff_check (clean)")
    if not handoff_check(dirty):
        print("HIT handoff_check: dirty handoff not flagged")
        hits_found = True
    else:
        print("PASS handoff_check (rejects incomplete)")
    return hits_found


# Covers catalogs/failure.json entries:
# missing_handoff, source_of_truth_mismatch, negative_framing


def failure_mode_safeguard_check(payload: dict) -> bool:
    """Return True (hit) when a payload shows a common failure-mode risk.

    Flags missing handoff_summary, source-of-truth mismatch on domain change,
    raw conversation-history keys, or negative-framing markers.
    """
    # missing_handoff
    if not payload.get("handoff_summary"):
        return True
    # source_of_truth_mismatch
    if payload.get("new_domain_term") and not payload.get("source_of_truth_updated"):
        return True
    # raw history
    if any(k in payload for k in ("conversation_history", "chat_history", "previous_turns")):
        return True
    # negative framing markers in text fields
    text = " ".join(str(v) for v in payload.values() if isinstance(v, str)).lower()
    negative_markers = ["do not", "don't", "never", "avoid", "must not", "cannot"]
    return any(m in text for m in negative_markers)


def check_failure_mode_safeguard_sample_cases() -> bool:
    """Return True if a failure-mode safeguard example fails."""
    clean = {
        "handoff_summary": "Outcome: complete. Artifacts: none. Next: idle.",
        "new_domain_term": False,
        "source_of_truth_updated": True,
    }
    dirty_missing = {"handoff_summary": ""}
    dirty_mismatch = {
        "handoff_summary": "ok",
        "new_domain_term": True,
        "source_of_truth_updated": False,
    }
    dirty_history = {"handoff_summary": "ok", "conversation_history": ["turn1"]}
    dirty_framing = {"handoff_summary": "Do not use negative framing."}
    hits_found = False
    if failure_mode_safeguard_check(clean):
        print("HIT failure_mode_safeguard_check: clean payload flagged")
        hits_found = True
    else:
        print("PASS failure_mode_safeguard_check (clean)")
    cases: list[tuple[str, dict]] = [
        ("missing handoff", dirty_missing),
        ("source mismatch", dirty_mismatch),
        ("history", dirty_history),
        ("negative framing", dirty_framing),
    ]
    for label, dirty in cases:
        if not failure_mode_safeguard_check(dirty):
            print(f"HIT failure_mode_safeguard_check: dirty {label} not flagged")
            hits_found = True
        else:
            print(f"PASS failure_mode_safeguard_check (rejects {label})")
    return hits_found


# Output-format selection rules from catalogs/choice.json (Milestone 0 hard-bound)
HARD_BOUND_FORMATS = {
    "human": "state_of_union_card",
    "machine": "compact_ledger_delta",
}


def output_format_selection_check(selection: dict) -> bool:
    """Return True (hit) when an output-format selection violates hard-bound rules.

    Flags a recipient/format mismatch or a missing required format field.
    """
    recipient = selection.get("recipient")
    fmt = selection.get("format")
    if not recipient or not fmt:
        return True
    expected = HARD_BOUND_FORMATS.get(recipient)
    return expected is None or fmt != expected


def check_output_format_selection_sample_cases() -> bool:
    """Return True if an output-format selection example fails."""
    clean_human = {"recipient": "human", "format": "state_of_union_card"}
    clean_machine = {"recipient": "machine", "format": "compact_ledger_delta"}
    dirty_mismatch = {"recipient": "human", "format": "compact_ledger_delta"}
    dirty_missing = {"recipient": "machine"}
    hits_found = False
    if output_format_selection_check(clean_human):
        print("HIT output_format_selection_check: clean human flagged")
        hits_found = True
    else:
        print("PASS output_format_selection_check (clean human)")
    if output_format_selection_check(clean_machine):
        print("HIT output_format_selection_check: clean machine flagged")
        hits_found = True
    else:
        print("PASS output_format_selection_check (clean machine)")
    cases: list[tuple[str, dict]] = [
        ("mismatch", dirty_mismatch),
        ("missing format", dirty_missing),
    ]
    for label, dirty in cases:
        if not output_format_selection_check(dirty):
            print(f"HIT output_format_selection_check: dirty {label} not flagged")
            hits_found = True
        else:
            print(f"PASS output_format_selection_check (rejects {label})")
    return hits_found


# Multi-user agnostic requirement: personal settings stay outside shared core
PERSONAL_SETTING_KEYS = {"api_key", "password", "user_email", "personal_model", "owner_secret"}


def multi_user_agnostic_check(payload: dict) -> bool:
    """Return True (hit) when a payload embeds a personal setting in shared context.

    A tenant-neutral payload carries an owner identifier and keeps personal keys absent.
    """
    if not payload.get("owner"):
        return True
    return any(k in payload for k in PERSONAL_SETTING_KEYS)


def check_multi_user_agnostic_sample_cases() -> bool:
    """Return True if a multi-user agnostic example fails."""
    clean = {"owner": "user-1", "preferred_format": "state_of_union_card"}
    dirty_no_owner = {"preferred_format": "state_of_union_card"}
    dirty_personal = {"owner": "user-1", "api_key": "secret"}
    hits_found = False
    if multi_user_agnostic_check(clean):
        print("HIT multi_user_agnostic_check: clean payload flagged")
        hits_found = True
    else:
        print("PASS multi_user_agnostic_check (clean)")
    cases: list[tuple[str, dict]] = [
        ("missing owner", dirty_no_owner),
        ("embedded personal key", dirty_personal),
    ]
    for label, dirty in cases:
        if not multi_user_agnostic_check(dirty):
            print(f"HIT multi_user_agnostic_check: dirty {label} not flagged")
            hits_found = True
        else:
            print(f"PASS multi_user_agnostic_check (rejects {label})")
    return hits_found


# Agnostic tooling contracts: selections stay decoupled from concrete implementations


def _contracts_from_tools(tools: list[object]) -> dict[str, set[str]]:
    """Group cataloged tool identifiers by their language-agnostic capability category."""
    result: dict[str, set[str]] = {}
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        category = tool.get("category")
        tool_id = tool.get("tool_id") or tool.get("id")
        if isinstance(category, str) and category and isinstance(tool_id, str) and tool_id:
            result.setdefault(category, set()).add(tool_id)
    return result


def load_agnostic_contracts(path: Path = Path("catalogs/tools.json")) -> dict[str, set[str]]:
    """Load agnostic contracts from the Tools catalog as {contract_id: set(implementations)}."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    contracts = data.get("agnostic_contracts")
    if isinstance(contracts, list):
        return {
            entry["id"]: set(entry.get("implementations", []))
            for entry in contracts
            if isinstance(entry, dict) and "id" in entry
        }
    tools = data.get("tools", [])
    return _contracts_from_tools(tools) if isinstance(tools, list) else {}


def agnostic_tooling_check(selection: dict) -> bool:
    """Return True (hit) when a tooling selection uses an unknown contract or implementation.

    A valid selection names a known contract and a listed implementation
    drawn from the Tools catalog.
    """
    contract = selection.get("contract")
    impl = selection.get("implementation")
    if not contract or not impl:
        return True
    allowed = load_agnostic_contracts().get(contract)
    return allowed is None or impl not in allowed


def check_agnostic_tooling_sample_cases() -> bool:
    """Return True if an agnostic tooling example fails."""
    clean = {"contract": "lint", "implementation": "ruff"}
    dirty_unknown = {"contract": "lint", "implementation": "unknown-linter"}
    dirty_missing = {"contract": "type_check"}
    hits_found = False
    if agnostic_tooling_check(clean):
        print("HIT agnostic_tooling_check: clean selection flagged")
        hits_found = True
    else:
        print("PASS agnostic_tooling_check (clean)")
    cases: list[tuple[str, dict]] = [
        ("unknown implementation", dirty_unknown),
        ("missing implementation", dirty_missing),
    ]
    for label, dirty in cases:
        if not agnostic_tooling_check(dirty):
            print(f"HIT agnostic_tooling_check: dirty {label} not flagged")
            hits_found = True
        else:
            print(f"PASS agnostic_tooling_check (rejects {label})")
    return hits_found


# Disagreeable harness: adversarial challenge on candidate outputs or claims
DISAGREEABLE_MARKERS = {"challenge", "second_opinion", "adversarial_review"}


def disagreeable_harness_check(payload: dict) -> bool:
    """Return True (hit) when a candidate claim lacks an adversarial challenge marker.

    A valid disagreeable-harness payload carries at least one challenge field.
    """
    has_marker = any(m in payload for m in DISAGREEABLE_MARKERS)
    has_claim = "claim" in payload or "output" in payload
    return has_claim and not has_marker


def check_disagreeable_harness_sample_cases() -> bool:
    """Return True if a disagreeable-harness example fails."""
    clean = {"claim": "the change is safe", "challenge": "review the edge case"}
    dirty_no_challenge = {"claim": "the change is safe"}
    dirty_empty = {"output": "done"}
    hits_found = False
    if disagreeable_harness_check(clean):
        print("HIT disagreeable_harness_check: clean payload flagged")
        hits_found = True
    else:
        print("PASS disagreeable_harness_check (clean)")
    cases: list[tuple[str, dict]] = [
        ("missing challenge", dirty_no_challenge),
        ("empty output", dirty_empty),
    ]
    for label, dirty in cases:
        if not disagreeable_harness_check(dirty):
            print(f"HIT disagreeable_harness_check: dirty {label} not flagged")
            hits_found = True
        else:
            print(f"PASS disagreeable_harness_check (rejects {label})")
    return hits_found


# Disagreeable crawl: deterministic check on fetched/crawled source inputs
CRAWL_TRUST_MARKERS = {"source_url", "fetched_at", "content_hash"}


def disagreeable_crawl_check(payload: dict) -> bool:
    """Return True (hit) when a crawled source lacks required trust markers.

    A valid crawl payload carries source_url, fetched_at, and content_hash.
    """
    has_source = "source" in payload or "url" in payload
    has_markers = all(m in payload for m in CRAWL_TRUST_MARKERS)
    return has_source and not has_markers


def check_disagreeable_crawl_sample_cases() -> bool:
    """Return True if a disagreeable-crawl example fails."""
    clean = {
        "source": "https://example.com/doc",
        "source_url": "https://example.com/doc",
        "fetched_at": "2026-12-04T00:00:00Z",
        "content_hash": "abc123",
    }
    dirty_missing = {"source": "https://example.com/doc"}
    dirty_partial = {"source": "https://example.com/doc", "source_url": "https://example.com/doc"}
    hits_found = False
    if disagreeable_crawl_check(clean):
        print("HIT disagreeable_crawl_check: clean payload flagged")
        hits_found = True
    else:
        print("PASS disagreeable_crawl_check (clean)")
    cases: list[tuple[str, dict]] = [
        ("missing markers", dirty_missing),
        ("partial markers", dirty_partial),
    ]
    for label, dirty in cases:
        if not disagreeable_crawl_check(dirty):
            print(f"HIT disagreeable_crawl_check: dirty {label} not flagged")
            hits_found = True
        else:
            print(f"PASS disagreeable_crawl_check (rejects {label})")
    return hits_found


# Multi-source pipeline: deterministic check on ordered source inputs
REQUIRED_SOURCE_FIELDS = {"source_id", "order", "content"}


def load_coordination_layer_ids(path: Path = Path("catalogs/choice.json")) -> set[str]:
    """Load coordination_layers IDs from the Choice catalog."""
    if not path.exists():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    layers = data.get("coordination_layers", [])
    return {entry["id"] for entry in layers if isinstance(entry, dict) and "id" in entry}


def multi_source_pipeline_check(payload: dict) -> bool:
    """Return True (hit) when a multi-source payload fails validation.

    Flags missing/empty/non-list sources, missing or invalid source fields,
    non-contiguous order, or an optional router/routing_layer outside the catalog.
    """
    sources = payload.get("sources")
    if not isinstance(sources, list) or not sources:
        return True
    invalid = False
    for src in sources:
        if not isinstance(src, dict):
            invalid = True
            break
        if not all(f in src for f in REQUIRED_SOURCE_FIELDS):
            invalid = True
            break
        sid = src.get("source_id")
        content = src.get("content")
        order = src.get("order")
        if (
            not isinstance(sid, str)
            or not sid.strip()
            or not isinstance(content, str)
            or not content.strip()
            or isinstance(order, bool)
            or not isinstance(order, int)
        ):
            invalid = True
            break
    if not invalid:
        orders = [s["order"] for s in sources]
        if orders != list(range(len(sources))):
            invalid = True
    if not invalid:
        catalog = load_coordination_layer_ids()
        for key in ("router", "routing_layer"):
            if key in payload:
                val = payload[key]
                if not isinstance(val, str) or not val.strip() or val not in catalog:
                    invalid = True
                    break
    return invalid


def check_multi_source_pipeline_sample_cases() -> bool:
    """Return True if a multi-source pipeline example fails."""
    clean = {
        "sources": [
            {"source_id": "a", "order": 0, "content": "first"},
            {"source_id": "b", "order": 1, "content": "second"},
        ]
    }
    clean_router = {
        "sources": [
            {"source_id": "a", "order": 0, "content": "first"},
            {"source_id": "b", "order": 1, "content": "second"},
        ],
        "router": next(iter(load_coordination_layer_ids()), ""),
    }
    dirty_missing_sources: dict = {}
    dirty_empty: dict = {"sources": []}
    dirty_not_list: dict = {"sources": "not-a-list"}
    dirty_missing_fields = {"sources": [{"source_id": "a", "content": "first"}]}
    dirty_empty_id = {"sources": [{"source_id": "", "order": 0, "content": "first"}]}
    dirty_empty_content = {"sources": [{"source_id": "a", "order": 0, "content": ""}]}
    dirty_bool_order = {"sources": [{"source_id": "a", "order": True, "content": "first"}]}
    dirty_non_int_order = {"sources": [{"source_id": "a", "order": "0", "content": "first"}]}
    dirty_order = {
        "sources": [
            {"source_id": "a", "order": 1, "content": "first"},
            {"source_id": "b", "order": 0, "content": "second"},
        ]
    }
    dirty_blank_router = {**clean, "router": ""}
    dirty_uncataloged = {**clean, "router": "not-in-catalog"}
    hits_found = False
    if multi_source_pipeline_check(clean):
        print("HIT multi_source_pipeline_check: clean payload flagged")
        hits_found = True
    else:
        print("PASS multi_source_pipeline_check (clean)")
    if multi_source_pipeline_check(clean_router):
        print("HIT multi_source_pipeline_check: clean router payload flagged")
        hits_found = True
    else:
        print("PASS multi_source_pipeline_check (clean router)")
    cases: list[tuple[str, dict]] = [
        ("missing sources", dirty_missing_sources),
        ("empty sources", dirty_empty),
        ("sources not list", dirty_not_list),
        ("missing fields", dirty_missing_fields),
        ("empty source_id", dirty_empty_id),
        ("empty content", dirty_empty_content),
        ("boolean order", dirty_bool_order),
        ("non-int order", dirty_non_int_order),
        ("unordered", dirty_order),
        ("blank router", dirty_blank_router),
        ("uncataloged router", dirty_uncataloged),
    ]
    for label, dirty in cases:
        if not multi_source_pipeline_check(dirty):
            print(f"HIT multi_source_pipeline_check: dirty {label} not flagged")
            hits_found = True
        else:
            print(f"PASS multi_source_pipeline_check (rejects {label})")
    return hits_found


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


def check_skill_contracts(skills_dir: Path = SKILLS_DIR) -> bool:
    """Return True when any living core or step skill contract fails validation."""
    hits_found = False
    core_paths = sorted((skills_dir / "core").glob("*.md"))
    step_paths = sorted(skills_dir.glob("*.md"))
    if not core_paths or not step_paths:
        print("HIT skill_contracts_check: expected core and step skill files")
        return True

    for path in core_paths:
        errors = validate_skill_contract_file(
            path,
            require_step_metadata=False,
            skills_dir=skills_dir,
        )
        if errors:
            print(f"HIT skill_contracts_check ({path}): {errors}")
            hits_found = True
        else:
            print(f"PASS skill_contracts_check ({path})")

    for path in step_paths:
        errors = validate_skill_contract_file(
            path,
            require_step_metadata=True,
            skills_dir=skills_dir,
        )
        if errors:
            print(f"HIT skill_contracts_check ({path}): {errors}")
            hits_found = True
        else:
            print(f"PASS skill_contracts_check ({path})")

    return hits_found


SCHEMA_VALIDATED_CATALOGS: dict[str, str] = {
    "tools.json": "tools.json",
    "gates.json": "gates.json",
    "models.json": "models.json",
    "harnesses.json": "harnesses.json",
    "routers.json": "routers.json",
    "resilience.json": "resilience.json",
}


def _validate_choice_catalog(data: dict) -> str | None:
    """Return an error string when choice.json violates Milestone 0 structural invariants."""
    entries = data.get("output_formats", [])
    formats = {entry.get("id") for entry in entries if isinstance(entry, dict)}
    missing_formats = sorted(set(HARD_BOUND_FORMATS.values()) - formats)
    if missing_formats or not isinstance(data.get("models"), list):
        return f"missing_formats={missing_formats} models_type={type(data.get('models'))}"
    return None


def _validate_catalog_schema(path: Path, data: dict, catalogs_dir: Path) -> str | None:
    """Validate migrated JSON catalogs against their centralized Draft 2020-12 schema."""
    schema_name = SCHEMA_VALIDATED_CATALOGS.get(path.name)
    if schema_name is None:
        return None
    schema_path = catalogs_dir / "schemas" / schema_name
    if not schema_path.exists():
        return f"missing schema {schema_path}"
    errors = validate_payload(data, load_schema(schema_path))
    return f"schema errors={errors}" if errors else None


def check_catalog_integrity(catalogs_dir: Path = Path("catalogs")) -> bool:
    """Return True when catalog JSON files, schemas, or Milestone 0 invariants fail."""
    hits_found = False
    catalog_paths = sorted(catalogs_dir.glob("*.json"))
    if not catalog_paths:
        print("HIT catalog_integrity_check: catalogs directory has zero JSON files")
        return True

    for path in catalog_paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"HIT catalog_integrity_check ({path}): {exc}")
            hits_found = True
            continue
        if not isinstance(data, dict):
            print(f"HIT catalog_integrity_check ({path}): expected JSON object")
            hits_found = True
            continue
        error = (
            _validate_choice_catalog(data)
            if path.name == "choice.json"
            else _validate_catalog_schema(path, data, catalogs_dir)
        )
        if error is not None:
            print(f"HIT catalog_integrity_check ({path}): {error}")
            hits_found = True
            continue
        print(f"PASS catalog_integrity_check ({path})")

    return hits_found


def gate_ratchet_review_check(record: dict) -> bool:
    """Return True (hit) when a gate-ratchet review record fails deterministic validation."""
    return bool(gate_ratchet_check(record))


def check_gate_ratchet_sample_cases() -> bool:
    """Return True if a gate-ratchet seed example fails."""
    clean_promote = build_gate_ratchet_record(
        gap_description="Model chose output format when recipient metadata was absent.",
        decision="promote_to_gate",
        rationale="Deterministic recipient check enforces catalog alignment at zero token cost.",
        target_gate="output_format_selection_check",
        scope_files=["harness/run_gates.py", "tests/test_skill_and_gate_seed.py"],
    )
    clean_model_only = build_gate_ratchet_record(
        gap_description="Model synthesized novel wording for an open architectural question.",
        decision="keep_model_only",
        rationale="Free-form synthesis remains open-ended until a repeatable rule emerges.",
    )
    cases: list[tuple[str, dict]] = [
        (
            "missing gap description",
            {"decision": "keep_model_only", "rationale": "Requires open-ended judgment."},
        ),
        (
            "invalid decision",
            {
                "gap_description": "Ambiguous step transition.",
                "decision": "auto_skip",
                "rationale": "Invalid decision enum.",
            },
        ),
        (
            "promote missing target gate",
            {
                "gap_description": "Repeated formatting drift.",
                "decision": "promote_to_gate",
                "rationale": "Deterministic check is viable.",
                "scope_files": ["harness/run_gates.py"],
            },
        ),
        (
            "promote missing scope files",
            {
                "gap_description": "Repeated formatting drift.",
                "decision": "promote_to_gate",
                "rationale": "Deterministic check is viable.",
                "target_gate": "format_gate",
            },
        ),
        (
            "negative framing rationale",
            {
                "gap_description": "Repeated formatting drift.",
                "decision": "keep_model_only",
                "rationale": "Do not promote this yet.",
            },
        ),
    ]
    hits_found = False
    for label, clean, expect_promote in (
        ("promote", clean_promote, True),
        ("keep model only", clean_model_only, False),
    ):
        outcome = evaluate_gate_ratchet(clean)
        if (
            gate_ratchet_review_check(clean)
            or outcome["status"] != "accepted"
            or outcome["promote"] is not expect_promote
        ):
            print(f"HIT gate_ratchet_review_check: clean {label} flagged ({outcome})")
            hits_found = True
        else:
            print(f"PASS gate_ratchet_review_check (clean {label})")
    for label, dirty in cases:
        outcome = evaluate_gate_ratchet(dirty)
        if not gate_ratchet_review_check(dirty) or outcome["status"] != "blocked":
            print(f"HIT gate_ratchet_review_check: dirty {label} not flagged ({outcome})")
            hits_found = True
        else:
            print(f"PASS gate_ratchet_review_check (rejects {label})")
    return hits_found


def main() -> int:
    """Run detectors on source-of-truth files, skills, catalogs, and real deltas."""
    checkers: list[Callable[[], bool]] = [
        check_source_files,
        check_handoff_delta,
        check_real_handoff_file,
        check_skill_contracts,
        check_catalog_integrity,
        check_anti_hardcoding,
        check_domain_terms,
        check_conversation_history_sample_cases,
        check_source_of_truth_drift_sample_cases,
        check_same_commit_source_of_truth_sample_cases,
        check_pr_metadata_sample_cases,
        check_projected_prompt_history_sample_cases,
        check_handoff_sample_cases,
        check_failure_mode_safeguard_sample_cases,
        check_output_format_selection_sample_cases,
        check_multi_user_agnostic_sample_cases,
        check_agnostic_tooling_sample_cases,
        check_disagreeable_harness_sample_cases,
        check_disagreeable_crawl_sample_cases,
        check_multi_source_pipeline_sample_cases,
        check_gate_ratchet_sample_cases,
    ]
    results = [checker() for checker in checkers]
    return 1 if any(results) else 0


if __name__ == "__main__":
    sys.exit(main())
