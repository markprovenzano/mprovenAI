"""Shared data-driven entry point for running deterministic gates.

Loads gate definitions defensively from ``catalogs/gates.json`` and failure rules
from ``catalogs/failures.json``, resolving output formats, skills, tools, and
routers from their granular catalogs. Used by local runs and GitHub Actions.
"""

import argparse
import json
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import (
    audit_catalog_hygiene,
    load_roadmap_slices,
    validate_catalog_curation_action,
    validate_catalog_entry_onboarding,
    validate_catalog_normalization,
    validate_catalog_onboarding_record,
    validate_harness_topology_parity,
    validate_roadmap_archiving,
)
from mprovenAI.harness.code_checks import (
    adr_presence_check,
    complexity_cap_check,
    dev_preflight_check,
    list_adr_selectable_options,
    load_adrs_catalog,
    lockfile_and_dependency_check,
    model_activation_check,
    module_boundary_check,
    resolve_adr_option,
    secret_scan_repository,
    static_security_scan,
    validate_adr_file,
    validate_adrs_catalog_sync,
)
from mprovenAI.harness.gates import (
    build_gate_ratchet_record,
    conversation_history_hits,
    evaluate_gate_ratchet,
    gate_ratchet_check,
    negative_framing_detector,
    stateful_drift_detector,
)
from mprovenAI.harness.harness import run_step
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data
from mprovenAI.harness.skills import (
    SKILLS_CATALOG_PATH,
    find_uncataloged_skill_files,
    load_skills_catalog_with_errors,
    select_verification_checks,
    validate_inline_skill_entry,
    validate_skill_contract_file,
)
from mprovenAI.harness.validate import (
    load_schema,
    validate_ledger_state,
    validate_payload,
    validate_step_decision,
)

GATES_CATALOG_PATH = Path("catalogs/gates.json")
FAILURES_CATALOG_PATH = Path("catalogs/failures.json")
OUTPUT_FORMATS_CATALOG_PATH = Path("catalogs/output_formats.json")
ROUTERS_CATALOG_PATH = Path("catalogs/routers.json")
TOOLS_CATALOG_PATH = Path("catalogs/tools.json")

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

HISTORY_PAYLOAD_KEYS = {"conversation_history", "messages", "transcript", "chat_log"}

REQUIRED_HANDOFF_MARKERS = [
    "Current repository state",
    "Checks",
    "Fresh-session starter",
    "python -m mprovenAI.harness.run_gates",
    "pre-commit run --all-files",
    "verified",
    "pending",
]

PERSONAL_SETTING_KEYS = {"api_key", "password", "user_email", "personal_model", "owner_secret"}
DISAGREEABLE_MARKERS = {"challenge", "second_opinion", "adversarial_review"}
CRAWL_TRUST_MARKERS = {"source_url", "fetched_at", "content_hash"}
REQUIRED_SOURCE_FIELDS = {"source_id", "order", "content"}

TEXT_DETECTORS: dict[str, Callable[[str], list[str]]] = {
    "negative_framing_detector": negative_framing_detector,
    "stateful_drift_detector": stateful_drift_detector,
    "conversation_history_hits": conversation_history_hits,
}


def _load_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a UTF-8 JSON object from disk without raising exceptions."""
    if not path.is_file():
        return None, f"catalog file missing: {path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"malformed or unreadable JSON ({path}): {exc}"
    if not isinstance(data, dict):
        return None, f"expected JSON object at root ({path})"
    return data, None


def load_gates_catalog(
    path: Path = GATES_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load gate entries and parse errors from ``catalogs/gates.json``."""
    data, load_error = _load_json_object(path)
    if load_error is not None or data is None:
        return [], [load_error or f"unable to load {path}"]

    raw_gates = data.get("gates")
    if not isinstance(raw_gates, list):
        return [], [f"{path}: missing or invalid 'gates' array"]

    gates: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, entry in enumerate(raw_gates):
        if not isinstance(entry, dict):
            errors.append(f"{path}: gates[{index}] expected JSON object")
            continue
        check_id = entry.get("check_id")
        gate_type = entry.get("gate_type")
        if not isinstance(check_id, str) or not check_id.strip():
            errors.append(f"{path}: gates[{index}] missing valid check_id")
            continue
        if not isinstance(gate_type, str) or not gate_type.strip():
            errors.append(f"{path}: gates[{index}] ({check_id}) missing valid gate_type")
            continue
        gates.append(entry)
    return gates, errors


def load_failures_catalog(
    path: Path = FAILURES_CATALOG_PATH,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Defensively load failure entries and parse errors from ``catalogs/failures.json``."""
    data, load_error = _load_json_object(path)
    if load_error is not None or data is None:
        return [], [load_error or f"unable to load {path}"]

    raw_failures = data.get("failures")
    if not isinstance(raw_failures, list):
        return [], [f"{path}: missing or invalid 'failures' array"]

    failures: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, entry in enumerate(raw_failures):
        if not isinstance(entry, dict):
            errors.append(f"{path}: failures[{index}] expected JSON object")
            continue
        failure_id = entry.get("failure_id")
        if not isinstance(failure_id, str) or not failure_id.strip():
            errors.append(f"{path}: failures[{index}] missing valid failure_id")
            continue
        failures.append(entry)
    return failures, errors


def load_output_format_rules(
    path: Path = OUTPUT_FORMATS_CATALOG_PATH,
) -> dict[str, str]:
    """Defensively load recipient-to-format mappings from ``catalogs/output_formats.json``."""
    data, load_error = _load_json_object(path)
    if load_error is not None or data is None:
        return {}
    entries = data.get("output_formats")
    if not isinstance(entries, list):
        return {}
    rules: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("hard_bound") is False:
            continue
        recipient = entry.get("recipient_type")
        format_id = entry.get("format_id")
        if (
            isinstance(recipient, str)
            and recipient.strip()
            and isinstance(format_id, str)
            and format_id.strip()
        ):
            rules[recipient.strip()] = format_id.strip()
    return rules


def load_router_ids(path: Path = ROUTERS_CATALOG_PATH) -> set[str]:
    """Defensively load cataloged router identifiers from ``catalogs/routers.json``."""
    data, load_error = _load_json_object(path)
    if load_error is not None or data is None:
        return set()
    routers = data.get("routers")
    if not isinstance(routers, list):
        return set()
    return {
        entry["router_id"].strip()
        for entry in routers
        if isinstance(entry, dict)
        and isinstance(entry.get("router_id"), str)
        and entry["router_id"].strip()
    }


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


def load_agnostic_contracts(path: Path = TOOLS_CATALOG_PATH) -> dict[str, set[str]]:
    """Defensively load agnostic contracts from ``catalogs/tools.json``."""
    data, load_error = _load_json_object(path)
    if load_error is not None or data is None:
        return {}
    contracts = data.get("agnostic_contracts")
    if isinstance(contracts, list):
        return {
            str(entry["id"]): set(entry.get("implementations", []))
            for entry in contracts
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        }
    tools = data.get("tools", [])
    return _contracts_from_tools(tools) if isinstance(tools, list) else {}


def _is_path_scope(target: str) -> bool:
    """Return True when a target_scope token refers to a filesystem path or glob."""
    return any(marker in target for marker in ("/", "\\", "*", "."))


def resolve_scope_paths(
    target_scope: Any,
    base_dir: Path = Path("."),
) -> list[Path]:
    """Defensively expand path and glob entries from a gate's ``target_scope``."""
    if not isinstance(target_scope, Sequence) or isinstance(target_scope, str | bytes):
        return []
    resolved: list[Path] = []
    seen: set[Path] = set()
    for token in target_scope:
        if not isinstance(token, str) or not token.strip() or not _is_path_scope(token):
            continue
        cleaned = token.strip()
        matches = (
            sorted(base_dir.glob(cleaned))
            if any(char in cleaned for char in ("*", "?", "["))
            else [base_dir / cleaned]
        )
        for match in matches:
            if match.is_file() and match not in seen:
                seen.add(match)
                resolved.append(match)
    return resolved


def _extract_payload_text(payload: Any) -> str:
    """Flatten string fields from a payload into searchable text."""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, Mapping):
        return " ".join(str(value) for value in payload.values() if isinstance(value, str))
    return ""


def evaluate_regex_exclusion(gate: Mapping[str, Any], text: str) -> list[str]:
    """Dynamically evaluate regex patterns and registered text detectors for a gate."""
    hits: list[str] = []
    detector_ref = gate.get("detector_ref")
    if isinstance(detector_ref, str) and detector_ref.strip():
        detector = TEXT_DETECTORS.get(detector_ref.strip())
        if detector is None:
            hits.append(f"unknown detector_ref: {detector_ref}")
        else:
            hits.extend(detector(text))

    patterns = gate.get("patterns")
    if isinstance(patterns, list):
        for raw_pattern in patterns:
            if not isinstance(raw_pattern, str) or not raw_pattern:
                hits.append("invalid non-string regex pattern in catalog")
                continue
            try:
                if re.search(raw_pattern, text):
                    hits.append(f"matched pattern: {raw_pattern}")
            except re.error as exc:
                hits.append(f"invalid regex pattern {raw_pattern!r}: {exc}")
    return hits


def evaluate_schema_validation(
    gate: Mapping[str, Any],
    payload: Any,
    base_dir: Path = Path("."),
) -> list[str]:
    """Dynamically validate a payload against the JSON schema declared on a gate."""
    schema_ref = gate.get("schema_ref")
    if not isinstance(schema_ref, str) or not schema_ref.strip():
        return ["missing schema_ref on schema_validation gate"]
    schema_path = base_dir / schema_ref.strip()
    if not schema_path.is_file():
        return [f"missing schema file: {schema_path}"]
    try:
        schema = load_schema(schema_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [f"invalid schema ({schema_path}): {exc}"]
    return validate_payload(payload, schema)


def evaluate_failure_rule(rule: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Dynamically evaluate one structured failure rule from ``catalogs/failures.json``."""
    check_type = rule.get("check_type")
    hit = False
    if check_type == "required_field":
        field = rule.get("field")
        hit = isinstance(field, str) and not bool(payload.get(field))
    elif check_type == "conditional_required_field":
        cond = rule.get("condition_field")
        req = rule.get("required_field")
        hit = (
            isinstance(cond, str)
            and isinstance(req, str)
            and bool(payload.get(cond))
            and not bool(payload.get(req))
        )
    elif check_type == "forbidden_keys":
        keys = rule.get("forbidden_keys")
        hit = isinstance(keys, list) and any(
            isinstance(key, str) and key in payload for key in keys
        )
    elif check_type == "regex_exclusion":
        hit = bool(evaluate_regex_exclusion(rule, _extract_payload_text(payload)))
    return hit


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


def conversation_history_check(text: str) -> list[str]:
    """Flag raw conversation-history markers in a projected context or prompt."""
    return conversation_history_hits(text)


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


def projected_prompt_history_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a projected prompt payload carries raw history keys or text."""
    for key in HISTORY_PAYLOAD_KEYS:
        if key in payload:
            return True
    context = " ".join([str(payload.get("context", "")), str(payload.get("system_prompt", ""))])
    return bool(conversation_history_hits(context))


def handoff_check(handoff_text: str) -> bool:
    """Return True (hit) when a handoff is missing a required section or marker."""
    lower = handoff_text.lower()
    return any(marker.lower() not in lower for marker in REQUIRED_HANDOFF_MARKERS)


def failure_mode_safeguard_check(
    payload: dict[str, Any],
    failures_path: Path = FAILURES_CATALOG_PATH,
) -> bool:
    """Return True (hit) when a payload triggers an active rule in ``catalogs/failures.json``."""
    failures, errors = load_failures_catalog(failures_path)
    active_rules = [
        entry
        for entry in failures
        if entry.get("status") == "active" and isinstance(entry.get("check_type"), str)
    ]
    if errors or not active_rules:
        return True
    return any(evaluate_failure_rule(rule, payload) for rule in active_rules)


def output_format_selection_check(
    selection: dict[str, Any],
    formats_path: Path = OUTPUT_FORMATS_CATALOG_PATH,
) -> bool:
    """Return True (hit) when a selection violates rules in ``catalogs/output_formats.json``."""
    recipient = selection.get("recipient")
    fmt = selection.get("format")
    if not isinstance(recipient, str) or not isinstance(fmt, str) or not recipient or not fmt:
        return True
    format_rules = load_output_format_rules(formats_path)
    expected = format_rules.get(recipient)
    return expected is None or fmt != expected


def multi_user_agnostic_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a payload embeds a personal setting in shared context."""
    if not payload.get("owner"):
        return True
    return any(key in payload for key in PERSONAL_SETTING_KEYS)


def agnostic_tooling_check(
    selection: dict[str, Any],
    tools_path: Path = TOOLS_CATALOG_PATH,
) -> bool:
    """Return True (hit) when a tooling selection uses an unknown contract or implementation."""
    contract = selection.get("contract")
    impl = selection.get("implementation")
    if not isinstance(contract, str) or not isinstance(impl, str) or not contract or not impl:
        return True
    allowed = load_agnostic_contracts(tools_path).get(contract)
    return allowed is None or impl not in allowed


def disagreeable_harness_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a candidate claim lacks an adversarial challenge marker."""
    has_marker = any(marker in payload for marker in DISAGREEABLE_MARKERS)
    has_claim = "claim" in payload or "output" in payload
    return has_claim and not has_marker


def disagreeable_crawl_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a crawled source lacks required trust markers."""
    has_source = "source" in payload or "url" in payload
    has_markers = all(marker in payload for marker in CRAWL_TRUST_MARKERS)
    return has_source and not has_markers


def _valid_source_item(src: Any) -> bool:
    """Verify one multi-source entry has non-blank identifiers, content, and integer order."""
    if not isinstance(src, dict) or not all(field in src for field in REQUIRED_SOURCE_FIELDS):
        return False
    sid = src.get("source_id")
    content = src.get("content")
    order = src.get("order")
    return (
        isinstance(sid, str)
        and bool(sid.strip())
        and isinstance(content, str)
        and bool(content.strip())
        and isinstance(order, int)
        and not isinstance(order, bool)
    )


def multi_source_pipeline_check(
    payload: dict[str, Any],
    routers_path: Path = ROUTERS_CATALOG_PATH,
) -> bool:
    """Return True (hit) when a multi-source payload fails validation against ``routers.json``."""
    sources = payload.get("sources")
    if not isinstance(sources, list) or not sources:
        return True
    if not all(_valid_source_item(src) for src in sources):
        return True
    orders = [src["order"] for src in sources]
    if orders != list(range(len(sources))):
        return True
    catalog = load_router_ids(routers_path)
    for key in ("router", "routing_layer"):
        if key in payload:
            val = payload[key]
            if not isinstance(val, str) or not val.strip() or val not in catalog:
                return True
    return False


def gate_ratchet_review_check(record: dict[str, Any]) -> bool:
    """Return True (hit) when a gate-ratchet review record fails deterministic validation."""
    return bool(gate_ratchet_check(record))


def runtime_secret_redaction_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a runtime payload contains unredacted secrets or PII."""
    return bool(scan_payload_sensitive_data(payload, check_pii=True))


PAYLOAD_CHECK_REGISTRY: dict[str, Callable[[dict[str, Any]], bool]] = {
    "handoff_presence_gate": lambda payload: not handoff_presence_gate(payload),
    "projected_prompt_history_check": projected_prompt_history_check,
    "source_of_truth_drift_check": source_of_truth_drift_check,
    "failure_mode_safeguard_check": failure_mode_safeguard_check,
    "output_format_selection_check": output_format_selection_check,
    "multi_user_agnostic_check": multi_user_agnostic_check,
    "agnostic_tooling_check": agnostic_tooling_check,
    "disagreeable_harness_check": disagreeable_harness_check,
    "disagreeable_crawl_check": disagreeable_crawl_check,
    "multi_source_pipeline_check": multi_source_pipeline_check,
    "gate_ratchet_check": gate_ratchet_review_check,
    "adr_presence_check": adr_presence_check,
    "runtime_secret_redaction_gate": runtime_secret_redaction_check,
}


def evaluate_gate_on_payload(
    gate: Mapping[str, Any],
    payload: Any,
    base_dir: Path = Path("."),
) -> list[str]:
    """Dynamically evaluate a catalog gate entry against an in-memory target payload."""
    gate_type = gate.get("gate_type")
    check_id = str(gate.get("check_id", "unknown"))
    if gate_type == "regex_exclusion":
        return evaluate_regex_exclusion(gate, _extract_payload_text(payload))
    if gate_type == "schema_validation":
        return evaluate_schema_validation(gate, payload, base_dir=base_dir)
    if gate_type == "python_check":
        checker = PAYLOAD_CHECK_REGISTRY.get(check_id)
        if checker is None:
            return [f"unregistered python_check payload evaluator: {check_id}"]
        if not isinstance(payload, dict):
            return [f"{check_id}: expected dict payload"]
        return [f"{check_id}: hit"] if checker(payload) else []
    return [f"{check_id}: unsupported gate_type {gate_type!r}"]


def _run_sample_cases(
    label: str,
    checker: Callable[[Any], bool],
    clean_cases: Sequence[tuple[str, Any]],
    dirty_cases: Sequence[tuple[str, Any]],
) -> bool:
    """Verify clean cases pass and dirty cases hit for a deterministic check."""
    hits_found = False
    for case_name, sample in clean_cases:
        if checker(sample):
            print(f"HIT {label}: clean {case_name} flagged")
            hits_found = True
        else:
            print(f"PASS {label} ({case_name})")
    for case_name, sample in dirty_cases:
        if not checker(sample):
            print(f"HIT {label}: dirty {case_name} unflagged")
            hits_found = True
        else:
            print(f"PASS {label} (rejects {case_name})")
    return hits_found


def check_source_files(
    gates_path: Path = GATES_CATALOG_PATH,
    base_dir: Path = Path("."),
) -> bool:
    """Run catalog-defined framing and stateful-drift gates across their declared scopes."""
    gates, errors = load_gates_catalog(gates_path)
    if errors:
        print(f"HIT check_source_files: {errors}")
        return True
    target_ids = {"negative_framing_detector", "stateful_drift_detector"}
    selected = [gate for gate in gates if gate.get("check_id") in target_ids]
    if len(selected) < len(target_ids):
        print("HIT check_source_files: missing framing or drift gate definitions in catalog")
        return True
    return any(_run_regex_exclusion_gate(gate, base_dir) for gate in selected)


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


def _load_schema_map_from_gates(
    gates_path: Path = GATES_CATALOG_PATH,
) -> dict[str, str]:
    """Defensively read the catalog-to-schema mapping from ``catalogs/gates.json``."""
    gates, _errors = load_gates_catalog(gates_path)
    for gate in gates:
        if gate.get("check_id") == "catalog_integrity_check":
            raw_map = gate.get("schema_map")
            if isinstance(raw_map, dict):
                return {
                    str(name): str(schema_path)
                    for name, schema_path in raw_map.items()
                    if isinstance(name, str) and isinstance(schema_path, str)
                }
    return {}


def _validate_catalog_schema(
    path: Path,
    data: dict[str, Any],
    schema_map: Mapping[str, str],
    base_dir: Path,
) -> str | None:
    """Validate a migrated JSON catalog against its centralized Draft 2020-12 schema."""
    schema_ref = schema_map.get(path.name)
    if schema_ref is None:
        return None
    schema_path = base_dir / schema_ref
    if not schema_path.is_file():
        return f"missing schema {schema_path}"
    try:
        schema = load_schema(schema_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return f"invalid schema {schema_path}: {exc}"
    errors = validate_payload(data, schema)
    return f"schema errors={errors}" if errors else None


def check_catalog_integrity(
    catalogs_dir: Path = Path("catalogs"),
    schema_map: Mapping[str, str] | None = None,
    base_dir: Path = Path("."),
) -> bool:
    """Return True when catalog JSON files or strict Draft 2020-12 schema validations fail."""
    hits_found = False
    catalog_paths = sorted(catalogs_dir.glob("*.json"))
    if not catalog_paths:
        print("HIT catalog_integrity_check: catalogs directory has zero JSON files")
        return True

    resolved_map = (
        schema_map
        if schema_map is not None
        else _load_schema_map_from_gates(base_dir / GATES_CATALOG_PATH)
    )
    for path in catalog_paths:
        data, load_error = _load_json_object(path)
        if load_error is not None or data is None:
            print(f"HIT catalog_integrity_check ({path}): {load_error}")
            hits_found = True
            continue
        error = _validate_catalog_schema(path, data, resolved_map, base_dir)
        if error is not None:
            print(f"HIT catalog_integrity_check ({path}): {error}")
            hits_found = True
            continue
        print(f"PASS catalog_integrity_check ({path})")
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


def _run_projected_prompt_history_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for projected_prompt_history_check."""
    return _run_sample_cases(
        "projected_prompt_history_check",
        projected_prompt_history_check,
        [("clean", {"system_prompt": "Step: init. Phase: INIT.", "context": "ledger slice"})],
        [("history", {"context": "ledger slice", "conversation_history": ["user: hi"]})],
    )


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


def _run_failure_mode_safeguard_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    failures_path: Path,
) -> bool:
    """Run sample verification for failure_mode_safeguard_check against catalogs/failures.json."""
    catalog_ref = gate.get("catalog_ref")
    resolved_failures = (
        base_dir / catalog_ref
        if isinstance(catalog_ref, str)
        and catalog_ref.strip()
        and failures_path == FAILURES_CATALOG_PATH
        else failures_path
    )
    clean = {
        "handoff_summary": "Outcome: complete. Artifacts: none. Next: idle.",
        "new_domain_term": False,
        "source_of_truth_updated": True,
    }
    dirty_cases = [
        ("missing handoff", {"handoff_summary": ""}),
        (
            "source mismatch",
            {
                "handoff_summary": "ok",
                "new_domain_term": True,
                "source_of_truth_updated": False,
            },
        ),
        ("history", {"handoff_summary": "ok", "conversation_history": ["turn1"]}),
        ("negative framing", {"handoff_summary": "Do not use negative framing."}),
    ]
    return _run_sample_cases(
        "failure_mode_safeguard_check",
        lambda sample: failure_mode_safeguard_check(sample, failures_path=resolved_failures),
        [("clean", clean)],
        dirty_cases,
    )


def _run_output_format_selection_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for output_format_selection_check against output_formats.json."""
    catalog_ref = gate.get("catalog_ref", str(OUTPUT_FORMATS_CATALOG_PATH))
    formats_path = base_dir / (
        catalog_ref
        if isinstance(catalog_ref, str) and catalog_ref.strip()
        else str(OUTPUT_FORMATS_CATALOG_PATH)
    )
    return _run_sample_cases(
        "output_format_selection_check",
        lambda sample: output_format_selection_check(sample, formats_path=formats_path),
        [
            ("clean human", {"recipient": "human", "format": "state_of_union_card"}),
            ("clean machine", {"recipient": "machine", "format": "compact_ledger_delta"}),
        ],
        [
            ("mismatch", {"recipient": "human", "format": "compact_ledger_delta"}),
            ("missing format", {"recipient": "machine"}),
        ],
    )


def _run_multi_user_agnostic_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for multi_user_agnostic_check."""
    return _run_sample_cases(
        "multi_user_agnostic_check",
        multi_user_agnostic_check,
        [("clean", {"owner": "user-1", "preferred_format": "state_of_union_card"})],
        [
            ("missing owner", {"preferred_format": "state_of_union_card"}),
            ("embedded personal key", {"owner": "user-1", "api_key": "secret"}),
        ],
    )


def _run_agnostic_tooling_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for agnostic_tooling_check against catalogs/tools.json."""
    catalog_ref = gate.get("catalog_ref", str(TOOLS_CATALOG_PATH))
    tools_path = base_dir / (
        catalog_ref
        if isinstance(catalog_ref, str) and catalog_ref.strip()
        else str(TOOLS_CATALOG_PATH)
    )
    return _run_sample_cases(
        "agnostic_tooling_check",
        lambda sample: agnostic_tooling_check(sample, tools_path=tools_path),
        [("clean", {"contract": "lint", "implementation": "ruff"})],
        [
            ("unknown implementation", {"contract": "lint", "implementation": "unknown-linter"}),
            ("missing implementation", {"contract": "type_check"}),
        ],
    )


def _run_disagreeable_harness_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for disagreeable_harness_check."""
    return _run_sample_cases(
        "disagreeable_harness_check",
        disagreeable_harness_check,
        [("clean", {"claim": "the change is safe", "challenge": "review the edge case"})],
        [
            ("missing challenge", {"claim": "the change is safe"}),
            ("empty output", {"output": "done"}),
        ],
    )


def _run_disagreeable_crawl_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for disagreeable_crawl_check."""
    clean = {
        "source": "https://example.com/doc",
        "source_url": "https://example.com/doc",
        "fetched_at": "2026-12-04T00:00:00Z",
        "content_hash": "abc123",
    }
    return _run_sample_cases(
        "disagreeable_crawl_check",
        disagreeable_crawl_check,
        [("clean", clean)],
        [
            ("missing markers", {"source": "https://example.com/doc"}),
            (
                "partial markers",
                {"source": "https://example.com/doc", "source_url": "https://example.com/doc"},
            ),
        ],
    )


def _run_multi_source_pipeline_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for multi_source_pipeline_check against catalogs/routers.json."""
    catalog_ref = gate.get("catalog_ref", str(ROUTERS_CATALOG_PATH))
    routers_path = base_dir / (
        catalog_ref
        if isinstance(catalog_ref, str) and catalog_ref.strip()
        else str(ROUTERS_CATALOG_PATH)
    )
    clean: dict[str, Any] = {
        "sources": [
            {"source_id": "a", "order": 0, "content": "first"},
            {"source_id": "b", "order": 1, "content": "second"},
        ]
    }
    router_ids = sorted(load_router_ids(routers_path))
    clean_router = {**clean, "router": router_ids[0] if router_ids else ""}
    dirty_cases: list[tuple[str, dict[str, Any]]] = [
        ("missing sources", {}),
        ("empty sources", {"sources": []}),
        ("sources not list", {"sources": "invalid"}),
        ("missing fields", {"sources": [{"source_id": "a", "content": "first"}]}),
        ("empty source_id", {"sources": [{"source_id": "", "order": 0, "content": "first"}]}),
        ("empty content", {"sources": [{"source_id": "a", "order": 0, "content": ""}]}),
        ("boolean order", {"sources": [{"source_id": "a", "order": True, "content": "first"}]}),
        ("non-int order", {"sources": [{"source_id": "a", "order": "0", "content": "first"}]}),
        (
            "unordered",
            {
                "sources": [
                    {"source_id": "a", "order": 1, "content": "first"},
                    {"source_id": "b", "order": 0, "content": "second"},
                ]
            },
        ),
        ("blank router", {**clean, "router": ""}),
        ("uncataloged router", {**clean, "router": "uncataloged-router"}),
    ]
    return _run_sample_cases(
        "multi_source_pipeline_check",
        lambda sample: multi_source_pipeline_check(sample, routers_path=routers_path),
        [("clean", clean), ("clean router", clean_router)],
        dirty_cases,
    )


def _run_gate_ratchet_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for gate_ratchet_check."""
    clean_promote = build_gate_ratchet_record(
        gap_description="Model chose output format when recipient metadata was absent.",
        decision="promote_to_gate",
        rationale="Deterministic recipient check enforces catalog alignment at zero token cost.",
        target_gate="output_format_selection_check",
        scope_files=["src/mprovenAI/harness/run_gates.py", "tests/test_skill_and_gate_seed.py"],
    )
    clean_model_only = build_gate_ratchet_record(
        gap_description="Model synthesized novel wording for an open architectural question.",
        decision="keep_model_only",
        rationale="Free-form synthesis remains open-ended until a repeatable rule emerges.",
    )
    dirty_cases: list[tuple[str, dict[str, Any]]] = [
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
                "scope_files": ["src/mprovenAI/harness/run_gates.py"],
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
    for label, dirty in dirty_cases:
        outcome = evaluate_gate_ratchet(dirty)
        if not gate_ratchet_review_check(dirty) or outcome["status"] != "blocked":
            print(f"HIT gate_ratchet_review_check: dirty {label} unflagged ({outcome})")
            hits_found = True
        else:
            print(f"PASS gate_ratchet_review_check (rejects {label})")
    return hits_found


def _run_secret_scan_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Scan repository files for hardcoded secrets and run gitleaks when available."""
    findings = secret_scan_repository(base_dir)
    if findings:
        print(f"HIT secret_scan: {findings}")
        return True
    print("PASS secret_scan")
    return False


def _run_lockfile_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify pyproject.toml metadata and confirm src imports match declared dependencies."""
    errors = lockfile_and_dependency_check(base_dir)
    if errors:
        print(f"HIT lockfile_check: {errors}")
        return True
    print("PASS lockfile_check")
    return False


def _run_module_boundary_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify layered import boundaries across projection and harness packages."""
    violations = module_boundary_check(base_dir)
    if violations:
        print(f"HIT module_boundary_check: {violations}")
        return True
    print("PASS module_boundary_check")
    return False


def _run_complexity_cap_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify McCabe cyclomatic complexity stays within cap across scoped Python files."""
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    violations = complexity_cap_check(paths, max_complexity=10)
    if violations:
        print(f"HIT complexity_cap: {violations}")
        return True
    print(f"PASS complexity_cap ({len(paths)} files)")
    return False


def _run_static_security_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Inspect scoped Python files via AST for unsafe execution or deserialization calls."""
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    findings = static_security_scan(paths)
    if findings:
        print(f"HIT static_security_scan: {findings}")
        return True
    print(f"PASS static_security_scan ({len(paths)} files)")
    return False


def _verify_catalog_backed_adr_options(base_dir: Path) -> bool:
    """Verify every catalog-backed ADR option set resolves selectable and default options."""
    entries, load_errors = load_adrs_catalog(base_dir / "catalogs" / "adrs.json")
    if load_errors:
        return True
    hits = False
    for entry in entries:
        if str(entry.get("review_disposition", "")).strip() != "catalog_backed":
            continue
        adr_id = str(entry.get("adr_id", ""))
        for binding in entry.get("option_catalogs", []):
            if not isinstance(binding, Mapping):
                continue
            topic_id = str(binding.get("topic_id", ""))
            selectable, sel_err = list_adr_selectable_options(adr_id, topic_id, base_dir=base_dir)
            resolved, err = resolve_adr_option(adr_id, topic_id, base_dir=base_dir)
            if sel_err is not None or not selectable or err is not None or resolved is None:
                print(
                    f"HIT adr_presence_check (option {adr_id}:{topic_id}): "
                    f"{sel_err or err or 'empty selectable set'}"
                )
                hits = True
    if not hits:
        print("PASS adr_presence_check (catalog-backed ADR options)")
    return hits


def _run_adr_presence_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Validate ADR files on disk, catalog-backed option sync, and ADR trigger enforcement."""
    adr_paths = [
        path
        for path in resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
        if path.parent.name == "adr"
    ]
    hits_found = False
    if not adr_paths:
        print("HIT adr_presence_check: zero ADR files found under docs/adr/")
        hits_found = True
    for adr_path in adr_paths:
        errors = validate_adr_file(adr_path)
        if errors:
            print(f"HIT adr_presence_check ({adr_path}): {errors}")
            hits_found = True
        else:
            print(f"PASS adr_presence_check ({adr_path})")

    sync_errors = validate_adrs_catalog_sync(base_dir)
    if sync_errors:
        print(f"HIT adr_presence_check (catalogs/adrs.json): {sync_errors}")
        hits_found = True
    else:
        print("PASS adr_presence_check (catalogs/adrs.json)")
        hits_found = _verify_catalog_backed_adr_options(base_dir) or hits_found

    sample_hit = _run_sample_cases(
        "adr_presence_check",
        adr_presence_check,
        [
            (
                "clean with adr_ref",
                {
                    "hard_to_reverse": True,
                    "surprising_behavior": True,
                    "real_tradeoff": True,
                    "adr_ref": "docs/adr/0001-deterministic-six-step-harness.md",
                },
            ),
            (
                "clean partial criteria",
                {"hard_to_reverse": True, "surprising_behavior": False, "real_tradeoff": True},
            ),
        ],
        [
            (
                "missing adr_ref on triggered decision",
                {"hard_to_reverse": True, "surprising_behavior": True, "real_tradeoff": True},
            )
        ],
    )
    return hits_found or sample_hit


def _run_dev_preflight_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify local .venv, pre-commit, and environment prerequisites with advisory guidance."""
    findings = dev_preflight_check(base_dir)
    if findings:
        print(f"ADVISORY dev_preflight_check: {findings}")
        return True
    print("PASS dev_preflight_check")
    return False


def _run_runtime_secret_redaction_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify runtime secret and PII redaction detection across clean and dirty samples."""
    synthetic_key = "".join(["sk-proj-", "A" * 24])
    synthetic_email = "user.sample" + "@" + "example.org"
    return _run_sample_cases(
        "runtime_secret_redaction_gate",
        runtime_secret_redaction_check,
        [("clean", {"context": "Step: init. Phase: INIT. secret://openbao/workspace/key"})],
        [
            ("unredacted secret", {"context": f"token={synthetic_key}"}),
            ("unredacted pii", {"handoff_summary": f"Contact {synthetic_email}"}),
        ],
    )


def _run_model_activation_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify model adapter readiness, acyclic fallbacks, secrets, and redaction compliance."""
    errors = model_activation_check(base_dir)
    if errors:
        print(f"HIT model_activation_gate: {errors}")
        return True
    print("PASS model_activation_gate")
    return False


def _run_harness_topology_parity_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify harnesses.json omits inline execution_stages and aligns with loop_topologies.json."""
    errors = validate_harness_topology_parity(base_dir)
    if errors:
        print(f"HIT harness_topology_parity_check: {errors}")
        return True
    print("PASS harness_topology_parity_check")
    return False


def _sample_onboarding_checks(base_dir: Path) -> bool:
    """Verify retention protection and deterministic onboarding checks reject invalid proposals."""
    retire_core = validate_catalog_curation_action(
        {"catalog_file": "models.json", "action": "retire"},
        base_dir=base_dir,
    )
    bad_catalog = validate_catalog_onboarding_record(
        {
            "catalog_file": "foundational_extra.json",
            "schema_path": "catalogs/schemas/foundational_extra.json",
            "collection_key": "foundational_extra",
            "entry_id_field": "item_id",
            "retention_class": "long_term_foundation",
            "allow_retirement": True,
            "curation_policy": {
                "max_recommended_lines": 300,
                "max_recommended_entries": 20,
                "split_strategy": "keep_unified",
                "overlap_watch_targets": [],
            },
            "entry_onboarding_requirements": {
                "require_schema_validation": True,
                "require_unique_id": True,
                "require_positive_framing": True,
                "require_secret_scan": True,
                "required_fields": ["item_id"],
                "cross_catalog_checks": [],
            },
            "owner_role": "developer",
            "single_responsibility_rationale": "Candidate foundational catalog.",
            "schema_maturity": "provisional",
            "status": "draft",
        },
        base_dir=base_dir,
    )
    bad_entry = validate_catalog_entry_onboarding(
        {
            "target_catalog": "models.json",
            "entry_id": "local_gpu_default",
            "target_status": "planned",
            "entry_payload": {"model_id": "local_gpu_default"},
            "provenance": {"submitted_by": "developer", "source": "manual_pr"},
            "onboarding_stage": "candidate",
            "schema_maturity": "provisional",
        },
        base_dir=base_dir,
    )
    if (
        retire_core["status"] != "blocked"
        or bad_catalog["status"] != "blocked"
        or bad_entry["status"] != "blocked"
    ):
        print(
            "HIT catalog_onboarding_and_retention_gate (self-checks): "
            f"retire={retire_core['status']} catalog={bad_catalog['status']} "
            f"entry={bad_entry['status']}"
        )
        return True
    print("PASS catalog_onboarding_and_retention_gate (retention + onboarding guards)")
    return False


def _run_catalog_onboarding_and_retention_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify catalog registry hygiene, long-term retention protection, and onboarding guards."""
    report = audit_catalog_hygiene(base_dir)
    if report["errors"]:
        print(f"HIT catalog_onboarding_and_retention_gate: {report['errors']}")
        return True
    protected_count = len(report["protected_catalogs"])
    oversized_names = [item["catalog_file"] for item in report["oversized_catalogs"]]
    print(
        f"PASS catalog_onboarding_and_retention_gate "
        f"(protected={protected_count}, split_candidates={oversized_names})"
    )
    return _sample_onboarding_checks(base_dir)


def _run_roadmap_archiving_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify completed slices reside in roadmap_completed.json with unique IDs and provenance."""
    raw_policy = gate.get("archive_policy")
    archive_policy = raw_policy if isinstance(raw_policy, Mapping) else None
    errors = validate_roadmap_archiving(base_dir, archive_policy=archive_policy)
    if errors:
        print(f"HIT roadmap_archiving_gate: {errors}")
        return True
    active_slices, completed_slices, load_errors = load_roadmap_slices(base_dir)
    if load_errors:
        print(f"HIT roadmap_archiving_gate: {load_errors}")
        return True
    print(
        f"PASS roadmap_archiving_gate "
        f"(active={len(active_slices)}, completed={len(completed_slices)})"
    )
    return False


def _run_catalog_normalization_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify catalog normalization, centralized onboarding separation, and foreign-key parity."""
    raw_policy = gate.get("normalization_policy")
    policy = raw_policy if isinstance(raw_policy, Mapping) else None
    errors = validate_catalog_normalization(base_dir, normalization_policy=policy)
    if errors:
        print(f"HIT catalog_normalization_gate: {errors}")
        return True
    print("PASS catalog_normalization_gate")
    return False


GateRunner = Callable[[Mapping[str, Any], Path, Path], bool]

PYTHON_GATE_RUNNERS: dict[str, GateRunner] = {
    "handoff_presence_gate": _run_handoff_presence_gate,
    "domain_term_check": _run_domain_term_gate,
    "projected_prompt_history_check": _run_projected_prompt_history_gate,
    "source_of_truth_drift_check": _run_source_of_truth_drift_gate,
    "same_commit_source_of_truth_check": _run_same_commit_sot_gate,
    "pr_metadata_check": _run_pr_metadata_gate,
    "handoff_check": _run_handoff_gate,
    "skill_contracts_check": _run_skill_contracts_gate,
    "failure_mode_safeguard_check": _run_failure_mode_safeguard_gate,
    "output_format_selection_check": _run_output_format_selection_gate,
    "multi_user_agnostic_check": _run_multi_user_agnostic_gate,
    "agnostic_tooling_check": _run_agnostic_tooling_gate,
    "disagreeable_harness_check": _run_disagreeable_harness_gate,
    "disagreeable_crawl_check": _run_disagreeable_crawl_gate,
    "multi_source_pipeline_check": _run_multi_source_pipeline_gate,
    "gate_ratchet_check": _run_gate_ratchet_gate,
    "secret_scan": _run_secret_scan_gate,
    "lockfile_check": _run_lockfile_gate,
    "module_boundary_check": _run_module_boundary_gate,
    "complexity_cap": _run_complexity_cap_gate,
    "static_security_scan": _run_static_security_gate,
    "adr_presence_check": _run_adr_presence_gate,
    "dev_preflight_check": _run_dev_preflight_gate,
    "runtime_secret_redaction_gate": _run_runtime_secret_redaction_gate,
    "model_activation_gate": _run_model_activation_gate,
    "harness_topology_parity_check": _run_harness_topology_parity_gate,
    "catalog_onboarding_and_retention_gate": _run_catalog_onboarding_and_retention_gate,
    "roadmap_archiving_gate": _run_roadmap_archiving_gate,
    "catalog_normalization_gate": _run_catalog_normalization_gate,
}


def _run_regex_exclusion_gate(gate: Mapping[str, Any], base_dir: Path) -> bool:
    """Execute a regex_exclusion gate dynamically over files in its target_scope."""
    check_id = str(gate.get("check_id", "regex_exclusion"))
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    hits_found = False
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"HIT {check_id} ({path}): unreadable file ({exc})")
            hits_found = True
            continue
        hits = evaluate_regex_exclusion(gate, text)
        if hits:
            print(f"HIT {check_id} ({path}): {hits}")
            hits_found = True
        else:
            print(f"PASS {check_id} ({path})")

    if check_id == "conversation_history_check":
        sample_hit = _run_sample_cases(
            "conversation_history_check",
            lambda text: bool(conversation_history_check(text)),
            [("clean", "Step: init. Phase: INIT.")],
            [("history", "Step: init. Phase: INIT. conversation history: user said hello")],
        )
        hits_found = hits_found or sample_hit
    return hits_found


def _extract_schema_map(raw_map: Any) -> dict[str, str] | None:
    """Normalize a raw schema_map dict from a catalog_integrity_check gate entry."""
    if not isinstance(raw_map, dict):
        return None
    return {
        str(name): str(ref)
        for name, ref in raw_map.items()
        if isinstance(name, str) and isinstance(ref, str)
    }


def _run_schema_validation_gate(gate: Mapping[str, Any], base_dir: Path) -> bool:
    """Execute a schema_validation gate dynamically against catalog or target JSON files."""
    check_id = str(gate.get("check_id", "schema_validation"))
    if check_id == "catalog_integrity_check":
        return check_catalog_integrity(
            catalogs_dir=base_dir / "catalogs",
            schema_map=_extract_schema_map(gate.get("schema_map")),
            base_dir=base_dir,
        )

    if check_id == "structural_validator":
        with tempfile.TemporaryDirectory() as tmp_dir:
            result = run_step(ledger_path=Path(tmp_dir) / "current.json")
        errors = evaluate_schema_validation(gate, result.get("delta"), base_dir=base_dir)
        ledger_errors = validate_ledger_state(result.get("state"))
        if errors or ledger_errors:
            print(f"HIT structural_validator: delta={errors} ledger={ledger_errors}")
            return True
        print("PASS structural_validator")
        return False

    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    if not paths:
        print(f"PASS {check_id} (no matching JSON files in scope)")
        return False
    hits_found = False
    for path in paths:
        data, load_error = _load_json_object(path)
        if load_error is not None or data is None:
            print(f"HIT {check_id} ({path}): {load_error}")
            hits_found = True
            continue
        errors = evaluate_schema_validation(gate, data, base_dir=base_dir)
        if errors:
            print(f"HIT {check_id} ({path}): {errors}")
            hits_found = True
        else:
            print(f"PASS {check_id} ({path})")
    return hits_found


def _run_cli_tool_gate(gate: Mapping[str, Any], base_dir: Path) -> bool:
    """Execute a safe catalog-declared CLI command without shell interpolation."""
    check_id = str(gate.get("check_id", "cli_tool"))
    template = gate.get("command_template")
    if not isinstance(template, str) or not template.strip():
        print(f"HIT {check_id}: missing command_template")
        return True
    try:
        tokens = shlex.split(template.strip())
    except ValueError as exc:
        print(f"HIT {check_id}: invalid command_template ({exc})")
        return True
    if not tokens:
        print(f"HIT {check_id}: empty command_template")
        return True
    if tokens[0] in {"python", "python3"}:
        tokens[0] = sys.executable

    try:
        proc = subprocess.run(
            tokens,
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        print(f"HIT {check_id}: command execution failed ({exc})")
        return True

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:300]
        print(f"HIT {check_id}: exit={proc.returncode} {detail}")
        return True
    print(f"PASS {check_id}")
    return False


def _run_ci_policy_gate(gate: Mapping[str, Any], base_dir: Path) -> bool:
    """Verify active CI policy markers are wired into repository GitHub Actions workflows."""
    check_id = str(gate.get("check_id", "ci_policy"))
    markers = gate.get("required_workflow_markers")
    if not isinstance(markers, list) or not markers:
        print(f"HIT {check_id}: active ci_policy requires required_workflow_markers")
        return True

    workflow_dir = base_dir / ".github" / "workflows"
    workflow_files = sorted(workflow_dir.glob("*.yml")) if workflow_dir.is_dir() else []
    if not workflow_files:
        print(f"HIT {check_id}: zero workflow YAML files found under {workflow_dir}")
        return True

    combined = "\n".join(path.read_text(encoding="utf-8") for path in workflow_files)
    missing = [
        str(marker)
        for marker in markers
        if isinstance(marker, str) and marker.strip() and marker not in combined
    ]
    if missing:
        print(f"HIT {check_id}: missing workflow markers {missing}")
        return True
    print(f"PASS {check_id}")
    return False


def _execute_single_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    failures_path: Path,
) -> bool:
    """Dispatch a single active gate defensively by its declared gate_type."""
    gate_type = gate.get("gate_type")
    check_id = str(gate.get("check_id", "unknown"))
    direct_runners: dict[str, Callable[[Mapping[str, Any], Path], bool]] = {
        "regex_exclusion": _run_regex_exclusion_gate,
        "schema_validation": _run_schema_validation_gate,
        "cli_tool": _run_cli_tool_gate,
        "ci_policy": _run_ci_policy_gate,
    }
    direct = direct_runners.get(str(gate_type))
    if direct is not None:
        return direct(gate, base_dir)
    if gate_type == "python_check":
        runner = PYTHON_GATE_RUNNERS.get(check_id)
        if runner is None:
            print(f"HIT {check_id}: unregistered python_check runner")
            return True
        return runner(gate, base_dir, failures_path)
    print(f"HIT {check_id}: unsupported active gate_type {gate_type!r}")
    return True


def _log_gate_hit_context(
    gate: Mapping[str, Any],
    failure_index: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Emit failure catalog context for a gate hit and return True when blocking."""
    check_id = str(gate.get("check_id", "unknown"))
    failure_id = gate.get("failure_id")
    if isinstance(failure_id, str) and failure_id in failure_index:
        failure = failure_index[failure_id]
        print(
            f"FAILURE_CONTEXT {check_id}: failure_id={failure_id} "
            f"severity={failure.get('severity')} "
            f"recovery_action={failure.get('recovery_action')}"
        )
    if bool(gate.get("blocking", True)):
        return True
    print(f"WARN {check_id}: non-blocking gate hit")
    return False


def _resolve_selected_gate_ids(  # noqa: PLR0913
    *,
    only_check_ids: Collection[str] | None,
    changed_files: Sequence[str] | None,
    harness_id: str | None,
    verification_profile_id: str | None,
    force_full: bool,
    gates_path: Path,
    skills_path: Path,
) -> tuple[set[str] | None, bool]:
    """Resolve optional scoped check IDs from caller filter or catalog check_selection_policy."""
    if only_check_ids is not None:
        return {str(cid).strip() for cid in only_check_ids if str(cid).strip()}, False
    if changed_files is None and verification_profile_id is None and not force_full:
        return None, False
    plan = select_verification_checks(
        changed_files or (),
        harness_id=harness_id or "dev",
        requested_profile_id=verification_profile_id,
        force_full=force_full,
        skills_catalog_path=skills_path,
        gates_catalog_path=gates_path,
    )
    if plan["status"] != "selected":
        print(f"HIT check_selection_policy: {plan['errors']}")
        return set(), True
    selected = plan["selected_check_ids"]
    skipped = plan["skipped_check_ids"]
    print(
        f"CHECK_PLAN skill={plan['skill_id']} profile={plan['selected_profile_id']} "
        f"tier={plan['verification_tier']} selected={len(selected)} "
        f"skipped={len(skipped)} est_tokens_saved={plan['estimated_tokens_saved']}"
    )
    return set(selected), False


def _filter_active_gates(
    active_gates: list[dict[str, Any]],
    selected_ids: set[str] | None,
) -> list[dict[str, Any]]:
    """Filter active gates by optional ``selected_ids`` while preserving catalog order."""
    if selected_ids is None:
        return active_gates
    return [gate for gate in active_gates if str(gate.get("check_id", "")).strip() in selected_ids]


def _run_gate_list(
    active_gates: Sequence[Mapping[str, Any]],
    failure_index: Mapping[str, Mapping[str, Any]],
    base_dir: Path,
    failures_path: Path,
) -> bool:
    """Execute each active gate and return True when any blocking gate hits."""
    hits_found = False
    for gate in active_gates:
        check_id = str(gate.get("check_id", "unknown"))
        try:
            gate_hit = _execute_single_gate(gate, base_dir, failures_path)
        except Exception as exc:  # noqa: BLE001
            print(f"HIT {check_id}: unexpected error ({exc})")
            gate_hit = True
        if gate_hit and _log_gate_hit_context(gate, failure_index):
            hits_found = True
    return hits_found


def run_gates_from_catalog(  # noqa: PLR0913
    gates_path: Path = GATES_CATALOG_PATH,
    failures_path: Path = FAILURES_CATALOG_PATH,
    base_dir: Path = Path("."),
    *,
    only_check_ids: Collection[str] | None = None,
    changed_files: Sequence[str] | None = None,
    harness_id: str | None = None,
    verification_profile_id: str | None = None,
    force_full: bool = False,
    skills_path: Path | None = None,
) -> int:
    """Load gates and failure metadata defensively from JSON catalogs and execute active rules."""
    gates, gate_errors = load_gates_catalog(gates_path)
    failures, failure_errors = load_failures_catalog(failures_path)
    failure_index = {entry["failure_id"]: entry for entry in failures}

    loader_errors = gate_errors + failure_errors
    for error in loader_errors:
        print(f"HIT catalog_loader: {error}")

    active_gates = [gate for gate in gates if gate.get("status", "active") == "active"]
    if not active_gates:
        print("HIT catalog_loader: zero active gates loaded")
        return 1

    resolved_skills_path = skills_path or (base_dir / SKILLS_CATALOG_PATH)
    selected_ids, plan_failed = _resolve_selected_gate_ids(
        only_check_ids=only_check_ids,
        changed_files=changed_files,
        harness_id=harness_id,
        verification_profile_id=verification_profile_id,
        force_full=force_full,
        gates_path=gates_path,
        skills_path=resolved_skills_path,
    )
    if plan_failed:
        return 1

    filtered_gates = _filter_active_gates(active_gates, selected_ids)
    gate_hits = _run_gate_list(filtered_gates, failure_index, base_dir, failures_path)
    return 1 if (bool(loader_errors) or gate_hits) else 0


def _build_cli_parser() -> argparse.ArgumentParser:
    """Build optional CLI argument parser preserving zero-arg full gate execution by default."""
    parser = argparse.ArgumentParser(description="Run deterministic mprovenAI catalog gates.")
    parser.add_argument(
        "--changed-files",
        nargs="*",
        default=None,
        help="Optional changed file paths used by the catalog check_selection_policy.",
    )
    parser.add_argument(
        "--harness",
        default="dev",
        help="Harness profile identifier used when resolving scoped verification checks.",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="Optional verification profile_id from catalogs/skills.json check_selection_policy.",
    )
    parser.add_argument(
        "--force-full",
        action="store_true",
        help="Escalate to the catalog full_verification profile explicitly.",
    )
    parser.add_argument(
        "--plan-only",
        action="store_true",
        help="Print the resolved JSON verification plan without executing gates.",
    )
    return parser


_CLI_FLAGS: frozenset[str] = frozenset(
    {"--changed-files", "--harness", "--profile", "--force-full", "--plan-only", "-h", "--help"}
)


def main(argv: Sequence[str] | None = None) -> int:
    """Run deterministic gates defined in ``catalogs/gates.json`` (full suite by default)."""
    if argv is None:
        raw_sys = sys.argv[1:]
        if not any(token in _CLI_FLAGS for token in raw_sys):
            return run_gates_from_catalog()
        parsed_argv = list(raw_sys)
    else:
        parsed_argv = list(argv)

    args = _build_cli_parser().parse_args(parsed_argv)
    if args.plan_only:
        plan = select_verification_checks(
            args.changed_files or (),
            harness_id=args.harness,
            requested_profile_id=args.profile,
            force_full=bool(args.force_full),
        )
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0 if plan["status"] == "selected" else 1
    return run_gates_from_catalog(
        changed_files=args.changed_files,
        harness_id=args.harness if args.changed_files is not None or args.profile else None,
        verification_profile_id=args.profile,
        force_full=bool(args.force_full),
    )


if __name__ == "__main__":
    sys.exit(main())
