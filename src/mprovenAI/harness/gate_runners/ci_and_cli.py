"""Schema validation, catalog integrity, CLI, CI policy, and failure-safeguard runners."""

import json
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import discover_catalog_paths
from mprovenAI.harness.gate_runners import FAILURES_CATALOG_PATH, GATES_CATALOG_PATH
from mprovenAI.harness.gate_runners.catalog_and_code import load_failures_catalog
from mprovenAI.harness.gate_runners.scope_and_text import (
    _emit_file_pass_summary,
    _extract_payload_text,
    _load_json_object,
    _record_file_pass,
    _run_sample_cases,
    evaluate_regex_exclusion,
    load_gates_catalog,
    resolve_scope_paths,
)
from mprovenAI.harness.harness import run_step
from mprovenAI.harness.validate import load_schema, validate_ledger_state, validate_payload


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
    canonical_name: str,
    data: dict[str, Any],
    schema_map: Mapping[str, str],
    base_dir: Path,
) -> str | None:
    """Validate a migrated JSON catalog against its centralized Draft 2020-12 schema."""
    schema_ref = schema_map.get(canonical_name)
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
    discovered = discover_catalog_paths(catalogs_dir)
    if not discovered:
        print("HIT catalog_integrity_check: catalogs directory has zero JSON files")
        return True

    resolved_map = (
        schema_map
        if schema_map is not None
        else _load_schema_map_from_gates(base_dir / GATES_CATALOG_PATH)
    )
    passed_labels: list[str] = []
    for canonical_name, path in discovered:
        data, load_error = _load_json_object(path)
        if load_error is not None or data is None:
            print(f"HIT catalog_integrity_check ({path}): {load_error}")
            hits_found = True
            continue
        error = _validate_catalog_schema(canonical_name, data, resolved_map, base_dir)
        if error is not None:
            print(f"HIT catalog_integrity_check ({path}): {error}")
            hits_found = True
            continue
        _record_file_pass("catalog_integrity_check", str(path), passed_labels)
    _emit_file_pass_summary("catalog_integrity_check", passed_labels)
    return hits_found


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
    passed_labels: list[str] = []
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
            _record_file_pass(check_id, str(path), passed_labels)
    _emit_file_pass_summary(check_id, passed_labels)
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
