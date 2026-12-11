"""Guided onboarding validation and non-mutating planned candidate batches."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import validate_catalog_entry_onboarding
from mprovenAI.harness.onboarding_engine.records import (
    _validate_companion_drafts,
    render_onboarding_record_from_preset,
)
from mprovenAI.harness.onboarding_engine.support import GATES_CATALOG_PATH
from mprovenAI.harness.skill_engine.catalog import SKILLS_CATALOG_PATH
from mprovenAI.harness.skill_engine.selection import select_verification_checks


def validate_guided_onboarding_submission(  # noqa: PLR0913
    preset_id: str,
    user_inputs: Mapping[str, Any],
    *,
    submitted_by: str = "end_user",
    source: str = "guided_setup",
    target_status: str | None = None,
    target_environments: Sequence[str] | None = None,
    harness_id: str = "dev",
    base_dir: Path = Path("."),
    presets_path: Path | None = None,
) -> dict[str, Any]:
    """Render, deterministically validate, and pair a guided submission with a scoped check plan."""
    rendered = render_onboarding_record_from_preset(
        preset_id,
        user_inputs,
        submitted_by=submitted_by,
        source=source,
        target_status=target_status,
        target_environments=target_environments,
        base_dir=base_dir,
        presets_path=presets_path,
    )
    if rendered["status"] != "rendered":
        return {
            **rendered,
            "checks_passed": [],
            "verification_plan": None,
        }

    target_catalog = str(rendered["target_catalog"])
    profile_id = str(rendered["verification_profile_id"])
    verification_plan = select_verification_checks(
        [f"catalogs/{target_catalog}"],
        harness_id=harness_id,
        requested_profile_id=profile_id,
        skills_catalog_path=base_dir / SKILLS_CATALOG_PATH,
        gates_catalog_path=base_dir / GATES_CATALOG_PATH,
    )

    if rendered.get("entry_kind") == "secret_ref":
        return {
            "status": "validated",
            "preset_id": preset_id,
            "entry_kind": "secret_ref",
            "target_catalog": target_catalog,
            "secret_ref": rendered["secret_ref"],
            "secret_setup": rendered["secret_setup"],
            "record": None,
            "checks_passed": [
                "secret_ref_format_valid",
                "secret_adapter_cataloged",
                "raw_secret_redaction_clean",
            ],
            "errors": [],
            "setup_steps": rendered["setup_steps"],
            "plain_english_steps": rendered["plain_english_steps"],
            "verification_plan": verification_plan,
            "guidance": rendered["guidance"],
        }

    companion_records = list(rendered.get("companion_records", []))
    validation = validate_catalog_entry_onboarding(rendered["record"], base_dir=base_dir)
    companion_errors = _validate_companion_drafts(companion_records, base_dir=base_dir)
    combined_errors = [*validation["errors"], *companion_errors]
    if validation["status"] != "validated" or companion_errors:
        return {
            "status": "blocked",
            "preset_id": preset_id,
            "entry_kind": rendered["entry_kind"],
            "target_catalog": target_catalog,
            "record": rendered["record"],
            "companion_records": companion_records,
            "checks_passed": [],
            "errors": combined_errors,
            "setup_steps": rendered["setup_steps"],
            "plain_english_steps": rendered["plain_english_steps"],
            "verification_plan": verification_plan,
            "guidance": (
                "Deterministic onboarding checks identified items to update ahead of saving: "
                f"{'; '.join(combined_errors)}."
            ),
        }

    return {
        "status": "validated",
        "preset_id": preset_id,
        "entry_kind": rendered["entry_kind"],
        "target_catalog": target_catalog,
        "record": {**rendered["record"], "onboarding_stage": "validated"},
        "companion_records": companion_records,
        "checks_passed": list(validation["checks_passed"]),
        "errors": [],
        "setup_steps": rendered["setup_steps"],
        "plain_english_steps": rendered["plain_english_steps"],
        "verification_plan": verification_plan,
        "guidance": (
            f"Candidate {rendered['entry_kind']} entry {rendered['record']['entry_id']!r} "
            "passed all deterministic schema, framing, secret, and cross-catalog checks."
        ),
    }


def _draft_single_planned_candidate(  # noqa: PLR0913
    index: int,
    candidate: Any,
    *,
    seen_keys: set[tuple[str, str]],
    submitted_by: str,
    source: str,
    harness_id: str,
    base_dir: Path,
    presets_path: Path | None,
) -> tuple[dict[str, Any], list[str]]:
    """Validate one staged candidate spec strictly as ``planned`` without disk mutations."""
    if not isinstance(candidate, Mapping):
        msg = f"candidates[{index}]: expected JSON object with preset_id and user_inputs"
        return {"index": index, "status": "blocked", "record": None, "errors": [msg]}, [msg]
    req_status = candidate.get("target_status")
    if req_status is not None and str(req_status).strip() != "planned":
        msg = f"candidates[{index}]: staged candidate drafting permits target_status='planned' only"
        return {
            "index": index,
            "preset_id": str(candidate.get("preset_id", "")),
            "status": "blocked",
            "record": None,
            "errors": [msg],
        }, [msg]
    preset_id = str(candidate.get("preset_id", "")).strip()
    user_inputs = candidate.get("user_inputs")
    if not isinstance(user_inputs, Mapping):
        msg = f"candidates[{index}]: user_inputs must be a JSON object"
        return {
            "index": index,
            "preset_id": preset_id,
            "status": "blocked",
            "record": None,
            "errors": [msg],
        }, [msg]
    result = validate_guided_onboarding_submission(
        preset_id,
        user_inputs,
        submitted_by=submitted_by,
        source=source,
        target_status="planned",
        harness_id=harness_id,
        base_dir=base_dir,
        presets_path=presets_path,
    )
    record = result.get("record")
    if result["status"] == "validated" and isinstance(record, Mapping):
        key = (str(record.get("target_catalog", "")), str(record.get("entry_id", "")))
        if key in seen_keys:
            dup_err = f"candidates[{index}]: duplicate staged entry {key[1]!r} in {key[0]}"
            blocked = {**result, "status": "blocked", "errors": [*result["errors"], dup_err]}
            return {"index": index, **blocked}, [dup_err]
        seen_keys.add(key)
    errs = [f"candidates[{index}]: {err}" for err in result.get("errors", [])]
    return {"index": index, **result}, errs


def draft_planned_candidate_batch(  # noqa: PLR0913
    candidates: Sequence[Mapping[str, Any]],
    *,
    submitted_by: str = "end_user",
    source: str = "guided_setup",
    harness_id: str = "dev",
    base_dir: Path = Path("."),
    presets_path: Path | None = None,
) -> dict[str, Any]:
    """Generate and validate a batch of ``planned`` catalog candidates without mutating catalogs."""
    seen_keys: set[tuple[str, str]] = set()
    results: list[dict[str, Any]] = []
    all_errors: list[str] = []
    for index, candidate in enumerate(candidates):
        item_result, item_errors = _draft_single_planned_candidate(
            index,
            candidate,
            seen_keys=seen_keys,
            submitted_by=submitted_by,
            source=source,
            harness_id=harness_id,
            base_dir=base_dir,
            presets_path=presets_path,
        )
        results.append(item_result)
        all_errors.extend(item_errors)
    validated_count = sum(1 for item in results if item["status"] == "validated")
    blocked_count = len(results) - validated_count
    overall_status = "validated" if results and blocked_count == 0 else "blocked"
    guidance = (
        f"All {validated_count} staged planned candidate entries passed deterministic checks with "
        "zero mutations to active catalogs."
        if overall_status == "validated"
        else (
            f"Staged candidate drafting found {blocked_count} blocked item(s) across "
            f"{len(results)} candidate(s); review errors while active catalogs remain untouched."
        )
    )
    return {
        "status": overall_status,
        "target_status": "planned",
        "catalogs_mutated": False,
        "validated_count": validated_count,
        "blocked_count": blocked_count,
        "results": results,
        "errors": all_errors,
        "guidance": guidance,
    }
