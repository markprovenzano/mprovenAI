"""Catalog failure loading plus code, security, boundary, and hygiene runners."""

from collections.abc import Mapping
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
    validate_live_wiring_contracts,
    validate_provider_quota_control_plane,
    validate_roadmap_archiving,
)
from mprovenAI.harness.catalog_hygiene_checks.curation import catalog_line_cap_check
from mprovenAI.harness.code_check_rules.claim_wiring import claim_vs_execution_wiring_check
from mprovenAI.harness.code_check_rules.complexity_and_security import DEFAULT_MAX_FILE_LINES
from mprovenAI.harness.code_checks import (
    canonical_model_slot_naming_check,
    complexity_cap_check,
    dev_preflight_check,
    lockfile_and_dependency_check,
    model_activation_check,
    module_boundary_check,
    module_size_cap_check,
    sandbox_boundary_check,
    secret_scan_repository,
    static_security_scan,
)
from mprovenAI.harness.gate_runners import FAILURES_CATALOG_PATH
from mprovenAI.harness.gate_runners.scope_and_text import (
    _load_json_object,
    _run_sample_cases,
    resolve_scope_paths,
)
from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data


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


def runtime_secret_redaction_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a runtime payload contains unredacted secrets or PII."""
    return bool(scan_payload_sensitive_data(payload, check_pii=True))


def _run_error_list_gate(check_id: str, errors: list[str]) -> bool:
    """Report PASS or HIT for a deterministic check returning a list of findings."""
    if errors:
        print(f"HIT {check_id}: {errors}")
        return True
    print(f"PASS {check_id}")
    return False


def _run_secret_scan_gate(_gate: Mapping[str, Any], base_dir: Path, _failures_path: Path) -> bool:
    """Scan repository files for hardcoded secrets and run gitleaks when available."""
    return _run_error_list_gate("secret_scan", secret_scan_repository(base_dir))


def _run_lockfile_gate(_gate: Mapping[str, Any], base_dir: Path, _failures_path: Path) -> bool:
    """Verify pyproject.toml metadata and confirm src imports match declared dependencies."""
    return _run_error_list_gate("lockfile_check", lockfile_and_dependency_check(base_dir))


def _run_module_boundary_gate(
    _gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify layered import boundaries across projection and harness packages."""
    return _run_error_list_gate("module_boundary_check", module_boundary_check(base_dir))


def _run_sandbox_boundary_gate(
    _gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify active sandbox tool bounds and confirm sandbox modules stay free of unsafe calls."""
    return _run_error_list_gate("sandbox_boundary_check", sandbox_boundary_check(base_dir))


def _run_claim_vs_execution_gate(
    _gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify dogfood claim verification stays wired for zero-token receipt cross-checks."""
    return _run_error_list_gate(
        "claim_vs_execution_verification", claim_vs_execution_wiring_check(base_dir)
    )


def _positive_line_count(value: Any) -> bool:
    """Return True when ``value`` is a positive line-count integer."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _max_file_lines(gate: Mapping[str, Any]) -> int:
    """Read the unconditional max_file_lines cap from a complexity_cap gate entry."""
    raw_max = gate.get("max_file_lines", DEFAULT_MAX_FILE_LINES)
    return raw_max if _positive_line_count(raw_max) else DEFAULT_MAX_FILE_LINES


def _run_complexity_cap_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify McCabe complexity and the unconditional max_file_lines cap across scoped files."""
    paths = resolve_scope_paths(gate.get("target_scope", []), base_dir=base_dir)
    violations = complexity_cap_check(paths, max_complexity=10)
    violations.extend(module_size_cap_check(paths, _max_file_lines(gate), base_dir=base_dir))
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


def _run_dev_preflight_gate(_gate: Mapping[str, Any], base_dir: Path, _failures_path: Path) -> bool:
    """Verify local .venv, pre-commit, and environment prerequisites with advisory guidance."""
    findings = dev_preflight_check(base_dir)
    if findings:
        print(f"ADVISORY dev_preflight_check: {findings}")
        return True
    print("PASS dev_preflight_check")
    return False


def _run_runtime_secret_redaction_gate(
    _gate: Mapping[str, Any], _base_dir: Path, _failures_path: Path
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
    _gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify model adapter readiness, acyclic fallbacks, secrets, and redaction compliance."""
    return _run_error_list_gate("model_activation_gate", model_activation_check(base_dir))


def _run_harness_topology_parity_gate(
    _gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify harnesses.json omits inline execution_stages and aligns with loop_topologies.json."""
    return _run_error_list_gate(
        "harness_topology_parity_check",
        validate_harness_topology_parity(base_dir),
    )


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
            "entry_id": "coordination_routed_default",
            "target_status": "planned",
            "entry_payload": {"model_id": "coordination_routed_default"},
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
    """Verify registry hygiene, retention protection, and unconditional catalog line caps."""
    report = audit_catalog_hygiene(base_dir)
    errors = [*report["errors"], *catalog_line_cap_check(base_dir)]
    if errors:
        print(f"HIT catalog_onboarding_and_retention_gate: {errors}")
        return True
    protected_count = len(report["protected_catalogs"])
    oversized_names = [item["catalog_file"] for item in report["oversized_catalogs"]]
    print(
        f"PASS catalog_onboarding_and_retention_gate "
        f"(protected={protected_count}, split_candidates={oversized_names})"
    )
    return _sample_onboarding_checks(base_dir)


def _run_roadmap_archiving_gate(
    gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify completed slices reside in roadmap_completed.json with unique IDs and provenance."""
    raw_policy = gate.get("archive_policy")
    errors = validate_roadmap_archiving(
        base_dir, archive_policy=raw_policy if isinstance(raw_policy, Mapping) else None
    )
    if errors:
        return _run_error_list_gate("roadmap_archiving_gate", errors)
    active_slices, completed_slices, load_errors = load_roadmap_slices(base_dir)
    if load_errors:
        return _run_error_list_gate("roadmap_archiving_gate", load_errors)
    print(
        f"PASS roadmap_archiving_gate (active={len(active_slices)}, "
        f"completed={len(completed_slices)})"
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
    return _run_error_list_gate(
        "catalog_normalization_gate",
        validate_catalog_normalization(base_dir, normalization_policy=policy),
    )


def _run_provider_quota_control_plane_gate(
    _gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify provider_quotas.json and catalogs/models.json control-plane invariants."""
    return _run_error_list_gate(
        "provider_quota_control_plane_gate", validate_provider_quota_control_plane(base_dir)
    )


def _run_canonical_model_slot_naming_gate(
    _gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify canonical slot naming, slot_kind parity, legacy aliases, and cross-catalog refs."""
    return _run_error_list_gate(
        "canonical_model_slot_naming_gate", canonical_model_slot_naming_check(base_dir)
    )


def _run_live_wiring_contract_gate(
    _gate: Mapping[str, Any], base_dir: Path, _failures_path: Path
) -> bool:
    """Verify core quota, drain, alias, and watchlist guardrails stay wired via AST."""
    return _run_error_list_gate(
        "live_wiring_contract_gate", validate_live_wiring_contracts(base_dir)
    )
