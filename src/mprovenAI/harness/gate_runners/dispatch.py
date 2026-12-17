"""Scoped gate selection, failure-catalog hit context, and CLI parsing."""

import argparse
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.skills import select_verification_checks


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
    parser.add_argument(
        "--verbose",
        action="store_true",
        help=(
            "Print every individual PASS line. The default prints one summary line per "
            "file-scoped check and every HIT line in full."
        ),
    )
    return parser


_CLI_FLAGS: frozenset[str] = frozenset(
    {
        "--changed-files",
        "--harness",
        "--profile",
        "--force-full",
        "--plan-only",
        "--verbose",
        "-h",
        "--help",
    }
)
