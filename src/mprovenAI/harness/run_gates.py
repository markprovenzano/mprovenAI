"""Shared data-driven entry point for running deterministic catalog gates."""

import json
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.gate_runners import (
    FAILURES_CATALOG_PATH,
    GATES_CATALOG_PATH,
    OUTPUT_FORMATS_CATALOG_PATH,
    ROUTERS_CATALOG_PATH,
    TOOLS_CATALOG_PATH,
)
from mprovenAI.harness.gate_runners.architecture import (
    _run_adapter_layer_dag_gate,
    _run_function_length_ratchet_gate,
)
from mprovenAI.harness.gate_runners.catalog_and_code import (
    _run_canonical_model_slot_naming_gate,
    _run_catalog_normalization_gate,
    _run_catalog_onboarding_and_retention_gate,
    _run_claim_vs_execution_gate,
    _run_complexity_cap_gate,
    _run_dev_preflight_gate,
    _run_harness_topology_parity_gate,
    _run_live_wiring_contract_gate,
    _run_lockfile_gate,
    _run_model_activation_gate,
    _run_module_boundary_gate,
    _run_provider_quota_control_plane_gate,
    _run_roadmap_archiving_gate,
    _run_runtime_secret_redaction_gate,
    _run_sandbox_boundary_gate,
    _run_secret_scan_gate,
    _run_static_security_gate,
    load_failures_catalog,
    runtime_secret_redaction_check,
)
from mprovenAI.harness.gate_runners.ci_and_cli import (
    _run_ci_policy_gate,
    _run_cli_tool_gate,
    _run_failure_mode_safeguard_gate,
    _run_schema_validation_gate,
    check_catalog_integrity,
    evaluate_failure_rule,
    evaluate_schema_validation,
    failure_mode_safeguard_check,
)
from mprovenAI.harness.gate_runners.dispatch import (
    _CLI_FLAGS,
    _build_cli_parser,
    _filter_active_gates,
    _log_gate_hit_context,
    _resolve_selected_gate_ids,
)
from mprovenAI.harness.gate_runners.docs_and_meta import (
    GENERIC_TITLES,
    MAX_DOMAIN_TERM_WORDS,
    REQUIRED_HANDOFF_MARKERS,
    REQUIRED_SECTIONS,
    SKIP_TERMS,
    _run_domain_term_gate,
    _run_handoff_gate,
    _run_handoff_presence_gate,
    _run_pr_metadata_gate,
    _run_same_commit_sot_gate,
    _run_skill_contracts_gate,
    _run_source_of_truth_drift_gate,
    check_real_handoff_file,
    check_skill_contracts,
    domain_term_check,
    handoff_check,
    handoff_presence_gate,
    pr_metadata_check,
    same_commit_source_of_truth_check,
    source_of_truth_drift_check,
)
from mprovenAI.harness.gate_runners.payload_checks import (
    PAYLOAD_CHECK_REGISTRY,
    PERSONAL_SETTING_KEYS,
    _run_agnostic_tooling_gate,
    _run_distinct_model_family_gate,
    _run_multi_user_agnostic_gate,
    _run_output_format_selection_gate,
    agnostic_tooling_check,
    evaluate_gate_on_payload,
    load_agnostic_contracts,
    load_output_format_rules,
    multi_user_agnostic_check,
    output_format_selection_check,
)
from mprovenAI.harness.gate_runners.review_checks import (
    CRAWL_TRUST_MARKERS,
    DISAGREEABLE_MARKERS,
    REQUIRED_SOURCE_FIELDS,
    _run_disagreeable_crawl_gate,
    _run_disagreeable_harness_gate,
    _run_gate_ratchet_gate,
    _run_multi_source_pipeline_gate,
    disagreeable_crawl_check,
    disagreeable_harness_check,
    gate_ratchet_review_check,
    load_router_ids,
    multi_source_pipeline_check,
)
from mprovenAI.harness.gate_runners.runtime_invariants import _run_adapter_runtime_invariants_gate
from mprovenAI.harness.gate_runners.scope_and_text import (
    HISTORY_PAYLOAD_KEYS,
    TEXT_DETECTORS,
    _run_anti_hardcoding_gate,
    _run_curation_cap_ratchet_gate,
    _run_package_sprawl_and_doc_budget_gate,
    _run_projected_prompt_history_gate,
    _run_regex_exclusion_gate,
    _run_uncataloged_policy_cap_gate,
    check_source_files,
    configure_gate_output,
    conversation_history_check,
    evaluate_regex_exclusion,
    load_gates_catalog,
    projected_prompt_history_check,
    resolve_scope_paths,
)
from mprovenAI.harness.skills import SKILLS_CATALOG_PATH, select_verification_checks

__all__ = [
    "CRAWL_TRUST_MARKERS",
    "DISAGREEABLE_MARKERS",
    "FAILURES_CATALOG_PATH",
    "GATE_RUNNERS",
    "GATES_CATALOG_PATH",
    "GENERIC_TITLES",
    "HISTORY_PAYLOAD_KEYS",
    "MAX_DOMAIN_TERM_WORDS",
    "OUTPUT_FORMATS_CATALOG_PATH",
    "PAYLOAD_CHECK_REGISTRY",
    "PERSONAL_SETTING_KEYS",
    "PYTHON_GATE_RUNNERS",
    "REQUIRED_HANDOFF_MARKERS",
    "REQUIRED_SECTIONS",
    "REQUIRED_SOURCE_FIELDS",
    "ROUTERS_CATALOG_PATH",
    "SKIP_TERMS",
    "TEXT_DETECTORS",
    "TOOLS_CATALOG_PATH",
    "GateRunner",
    "agnostic_tooling_check",
    "check_catalog_integrity",
    "check_real_handoff_file",
    "check_skill_contracts",
    "check_source_files",
    "conversation_history_check",
    "disagreeable_crawl_check",
    "disagreeable_harness_check",
    "domain_term_check",
    "evaluate_failure_rule",
    "evaluate_gate_on_payload",
    "evaluate_regex_exclusion",
    "evaluate_schema_validation",
    "failure_mode_safeguard_check",
    "gate_ratchet_review_check",
    "handoff_check",
    "handoff_presence_gate",
    "load_agnostic_contracts",
    "load_failures_catalog",
    "load_gates_catalog",
    "load_output_format_rules",
    "load_router_ids",
    "main",
    "multi_source_pipeline_check",
    "multi_user_agnostic_check",
    "output_format_selection_check",
    "pr_metadata_check",
    "projected_prompt_history_check",
    "resolve_scope_paths",
    "run_gates_from_catalog",
    "runtime_secret_redaction_check",
    "same_commit_source_of_truth_check",
    "source_of_truth_drift_check",
]

GateRunner = Callable[[Mapping[str, Any], Path, Path], bool]


GATE_RUNNERS: dict[str, GateRunner] = {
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
    "distinct_model_family_gate": _run_distinct_model_family_gate,
    "anti_hardcoding_gate": _run_anti_hardcoding_gate,
    "secret_scan": _run_secret_scan_gate,
    "lockfile_check": _run_lockfile_gate,
    "module_boundary_check": _run_module_boundary_gate,
    "claim_vs_execution_verification": _run_claim_vs_execution_gate,
    "sandbox_boundary_check": _run_sandbox_boundary_gate,
    "complexity_cap": _run_complexity_cap_gate,
    "static_security_scan": _run_static_security_gate,
    "uncataloged_policy_cap_gate": _run_uncataloged_policy_cap_gate,
    "dev_preflight_check": _run_dev_preflight_gate,
    "runtime_secret_redaction_gate": _run_runtime_secret_redaction_gate,
    "model_activation_gate": _run_model_activation_gate,
    "harness_topology_parity_check": _run_harness_topology_parity_gate,
    "catalog_onboarding_and_retention_gate": _run_catalog_onboarding_and_retention_gate,
    "curation_cap_ratchet_gate": _run_curation_cap_ratchet_gate,
    "package_sprawl_and_doc_budget_gate": _run_package_sprawl_and_doc_budget_gate,
    "roadmap_archiving_gate": _run_roadmap_archiving_gate,
    "catalog_normalization_gate": _run_catalog_normalization_gate,
    "provider_quota_control_plane_gate": _run_provider_quota_control_plane_gate,
    "canonical_model_slot_naming_gate": _run_canonical_model_slot_naming_gate,
    "live_wiring_contract_gate": _run_live_wiring_contract_gate,
    "adapter_runtime_invariants_gate": _run_adapter_runtime_invariants_gate,
    "function_length_ratchet_gate": _run_function_length_ratchet_gate,
    "adapter_layer_dag_gate": _run_adapter_layer_dag_gate,
}

PYTHON_GATE_RUNNERS = GATE_RUNNERS


def _execute_single_gate(gate: Mapping[str, Any], base_dir: Path, failures_path: Path) -> bool:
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
        runner = GATE_RUNNERS.get(check_id)
        if runner is None:
            print(f"HIT {check_id}: unregistered python_check runner")
            return True
        return runner(gate, base_dir, failures_path)
    print(f"HIT {check_id}: unsupported active gate_type {gate_type!r}")
    return True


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
    verbose: bool = False,
) -> int:
    """Load gates and failure metadata defensively from JSON catalogs and execute active rules."""
    configure_gate_output(verbose=verbose)
    try:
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
    finally:
        configure_gate_output(verbose=False)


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
        verbose=bool(args.verbose),
    )


if __name__ == "__main__":
    sys.exit(main())
