"""Scope resolution plus regex, framing, history, and sample-case runners."""

import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import (
    discover_catalog_paths,
    iter_catalog_source_files,
    load_catalog_payload,
)
from mprovenAI.harness.code_checks import (
    anti_hardcoding_check,
    curation_cap_ratchet_check,
    package_sprawl_and_doc_budget_check,
    uncataloged_policy_cap_check,
)
from mprovenAI.harness.gate_runners import GATES_CATALOG_PATH
from mprovenAI.harness.gates import (
    conversation_history_hits,
    negative_framing_detector,
    stateful_drift_detector,
)

HISTORY_PAYLOAD_KEYS = {"conversation_history", "messages", "transcript", "chat_log"}

_GATE_OUTPUT = {"verbose": False}


def configure_gate_output(*, verbose: bool) -> None:
    """Select compact PASS summaries or one PASS line per file."""
    _GATE_OUTPUT["verbose"] = verbose


def _record_file_pass(check_id: str, label: str, passed_labels: list[str]) -> None:
    """Record a passing file, printing it immediately when verbose output is enabled."""
    if _GATE_OUTPUT["verbose"]:
        print(f"PASS {check_id} ({label})")
        return
    passed_labels.append(label)


def _emit_file_pass_summary(check_id: str, passed_labels: list[str]) -> None:
    """Print one summary line for compact mode. Verbose mode already printed each file."""
    if _GATE_OUTPUT["verbose"] or not passed_labels:
        return
    print(f"PASS {check_id} ({len(passed_labels)} files)")


TEXT_DETECTORS: dict[str, Callable[[str], list[str]]] = {
    "negative_framing_detector": negative_framing_detector,
    "stateful_drift_detector": stateful_drift_detector,
    "conversation_history_hits": conversation_history_hits,
}


def _load_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a UTF-8 JSON object from a single file or domain shard folder."""
    return load_catalog_payload(path)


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


def _is_path_scope(target: str) -> bool:
    """Return True when a target_scope token refers to a filesystem path or glob."""
    return any(marker in target for marker in ("/", "\\", "*", "."))


def _expand_scope_token(cleaned: str, base_dir: Path) -> list[Path]:
    """Expand one scope token into concrete files, including sharded JSON catalog files."""
    if any(char in cleaned for char in ("*", "?", "[")):
        matches = [path for path in sorted(base_dir.glob(cleaned)) if path.is_file()]
        if cleaned.endswith("/*.json"):
            prefix = cleaned[: -len("/*.json")]
            if not any(char in prefix for char in ("*", "?", "[")):
                parent = base_dir / prefix
                for _name, target in discover_catalog_paths(parent):
                    matches.extend(iter_catalog_source_files(target))
        return matches
    candidate = base_dir / cleaned
    if candidate.is_file():
        return [candidate]
    return iter_catalog_source_files(candidate)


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
        for match in _expand_scope_token(token.strip(), base_dir):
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


def conversation_history_check(text: str) -> list[str]:
    """Flag raw conversation-history markers in a projected context or prompt."""
    return conversation_history_hits(text)


def projected_prompt_history_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a projected prompt payload carries raw history keys or text."""
    for key in HISTORY_PAYLOAD_KEYS:
        if key in payload:
            return True
    context = " ".join([str(payload.get("context", "")), str(payload.get("system_prompt", ""))])
    return bool(conversation_history_hits(context))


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


def _run_uncataloged_policy_cap_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Flag uncataloged static policy caps in adapters and unapproved catalog static knobs."""
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    ratchet_policy = gate.get("static_knob_ratchet_policy")
    findings = uncataloged_policy_cap_check(
        paths,
        base_dir=base_dir,
        ratchet_policy=ratchet_policy if isinstance(ratchet_policy, Mapping) else None,
    )
    if findings:
        print(f"HIT uncataloged_policy_cap_gate: {findings}")
        return True
    print(f"PASS uncataloged_policy_cap_gate ({len(paths)} files)")
    return False


def _run_curation_cap_ratchet_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Block catalog line-cap, module line-cap, or static-knob baseline inflation."""
    raw_policy = gate.get("curation_cap_ratchet_policy")
    findings = curation_cap_ratchet_check(
        base_dir, policy=raw_policy if isinstance(raw_policy, Mapping) else None
    )
    if findings:
        print(f"HIT curation_cap_ratchet_gate: {findings}")
        return True
    print("PASS curation_cap_ratchet_gate")
    return False


def _run_package_sprawl_and_doc_budget_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Enforce package module-count ratchets and small-model doc paragraph character budgets."""
    raw_policy = gate.get("sprawl_and_doc_budget_policy")
    findings = package_sprawl_and_doc_budget_check(
        base_dir, policy=raw_policy if isinstance(raw_policy, Mapping) else None
    )
    if findings:
        print(f"HIT package_sprawl_and_doc_budget_gate: {findings}")
        return True
    print("PASS package_sprawl_and_doc_budget_gate")
    return False


def _run_anti_hardcoding_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify core, adapter, and test modules stay free of hardcoded models, counts, or literals."""
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    raw_patterns = gate.get("patterns")
    patterns = [str(item) for item in raw_patterns] if isinstance(raw_patterns, list) else []
    findings = anti_hardcoding_check(paths, patterns=patterns, base_dir=base_dir)
    if findings:
        print(f"HIT anti_hardcoding_gate: {findings}")
        return True
    print(f"PASS anti_hardcoding_gate ({len(paths)} files)")
    return False


def _run_regex_exclusion_gate(gate: Mapping[str, Any], base_dir: Path) -> bool:
    """Execute a regex_exclusion gate dynamically over files in its target_scope."""
    check_id = str(gate.get("check_id", "regex_exclusion"))
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    hits_found = False
    passed_labels: list[str] = []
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
            _record_file_pass(check_id, str(path), passed_labels)
    _emit_file_pass_summary(check_id, passed_labels)

    if check_id == "conversation_history_check":
        sample_hit = _run_sample_cases(
            "conversation_history_check",
            lambda text: bool(conversation_history_check(text)),
            [("clean", "Step: init. Phase: INIT.")],
            [("history", "Step: init. Phase: INIT. conversation history: user said hello")],
        )
        hits_found = hits_found or sample_hit
    return hits_found
