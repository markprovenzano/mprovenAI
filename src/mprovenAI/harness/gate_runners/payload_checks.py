"""In-memory payload checks for output formats, tenants, and tooling contracts."""

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.code_checks import (
    distinct_model_family_check,
    distinct_model_family_wiring_check,
)
from mprovenAI.harness.gate_runners import OUTPUT_FORMATS_CATALOG_PATH, TOOLS_CATALOG_PATH
from mprovenAI.harness.gate_runners.catalog_and_code import runtime_secret_redaction_check
from mprovenAI.harness.gate_runners.ci_and_cli import (
    evaluate_schema_validation,
    failure_mode_safeguard_check,
)
from mprovenAI.harness.gate_runners.docs_and_meta import (
    handoff_presence_gate,
    source_of_truth_drift_check,
)
from mprovenAI.harness.gate_runners.review_checks import (
    disagreeable_crawl_check,
    disagreeable_harness_check,
    gate_ratchet_review_check,
    multi_source_pipeline_check,
)
from mprovenAI.harness.gate_runners.scope_and_text import (
    _extract_payload_text,
    _load_json_object,
    _run_sample_cases,
    evaluate_regex_exclusion,
    projected_prompt_history_check,
)

PERSONAL_SETTING_KEYS = {"api_key", "password", "user_email", "personal_model", "owner_secret"}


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
    "distinct_model_family_gate": lambda payload: bool(distinct_model_family_check(payload)),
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


def _run_distinct_model_family_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Verify Drafter/Checker distinct-provider and distinct-family enforcement and wiring."""
    wiring_errors = distinct_model_family_wiring_check(base_dir)
    if wiring_errors:
        print(f"HIT distinct_model_family_gate: {wiring_errors}")
        return True
    sample_hit = _run_sample_cases(
        "distinct_model_family_gate",
        lambda pair: bool(distinct_model_family_check(pair)),
        [
            (
                "distinct provider and family",
                {
                    "drafter_provider": "synth_prov_a",
                    "drafter_model": "synth-alpha-70b",
                    "checker_provider": "synth_prov_b",
                    "checker_model": "synth-beta-20b",
                },
            ),
            (
                "explicit opt-in",
                {
                    "drafter_provider": "synth_prov_a",
                    "drafter_model": "synth-family-120b",
                    "checker_provider": "synth_prov_b",
                    "checker_model": "synth-family:20b",
                    "allow_same_family": True,
                },
            ),
        ],
        [
            (
                "same family size variants",
                {
                    "drafter_provider": "synth_prov_a",
                    "drafter_model": "synth-org/synth-family-120b",
                    "checker_provider": "synth_prov_b",
                    "checker_model": "synth-family:20b",
                },
            ),
            (
                "same family tier variants",
                {
                    "drafter_provider": "synth_prov_a",
                    "drafter_model": "synth-flash-preview",
                    "checker_provider": "synth_prov_b",
                    "checker_model": "synth-flash-lite-preview",
                },
            ),
            (
                "same canonical provider",
                {
                    "drafter_provider": "synth_prov_a",
                    "drafter_model": "synth-alpha-7b",
                    "checker_provider": "synth_prov_a",
                    "checker_model": "synth-beta-7b",
                },
            ),
        ],
    )
    return sample_hit
