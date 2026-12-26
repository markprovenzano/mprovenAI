"""Dynamic data-driven SYS-001 end-to-end pipeline orchestrator."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.external_workspace import resolve_catalog_root
from adapters.dogfood_parts.loop import (
    CheckerLoopRunner,
    DrafterCallback,
    VerificationRunner,
    run_dogfood_builder_loop,
)
from adapters.model_check_parts.feedback_routing import load_routing_feedback
from adapters.onboarding_parts.discovery import run_runtime_doctor
from adapters.pipeline_parts.receipt import (
    assemble_pipeline_receipt,
    catalog_tree_fingerprint,
    project_pipeline_warehouse,
)
from adapters.pipeline_parts.routing import select_pipeline_route
from adapters.promote_parts.pr_boundary import PromotionRequest, promote_via_pr_boundary
from adapters.quota import shared_governor
from adapters.quota_parts.admission import TelemetryAdmissionController
from adapters.sandbox_parts.policy import resolve_confined_path
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import verify_telemetry_redaction

DoctorRunner = Callable[..., Mapping[str, Any]]


@dataclass(frozen=True)
class PipelineRequest:
    """Inputs for one strictly dynamic SYS-001 end-to-end pipeline execution."""

    task_prompt: str
    workspace_root: Path = Path(".")
    target_files: tuple[str, ...] = ()
    test_targets: tuple[str, ...] = ()
    task_class: str = "standard"
    task_domain: str | None = None
    harness_id: str = "dev"
    stakes: str | None = None
    dry_run: bool = True
    external_workspace: bool = False
    catalog_root: Path | None = None
    trajectory_log_path: Path | None = None
    analytics_db_path: Path | None = None
    routing_feedback_path: Path | None = None
    quota_state_path: Path | None = None
    golden_trajectory_id: str | None = None
    scoped_gates: bool = True
    protect_catalogs: bool = True


def _load_json_catalog(path: Path) -> dict[str, Any]:
    loaded, err = load_catalog_payload(path)
    return dict(loaded) if err is None and isinstance(loaded, Mapping) else {}


def _pre_gate_intake(
    req: PipelineRequest, workspace: Path
) -> tuple[bool, list[str], tuple[str, ...]]:
    """Run deterministic pre-execution intake redaction and workspace boundary gates."""
    violations: list[str] = []
    if not str(req.task_prompt or "").strip():
        violations.append("task_prompt must be non-empty")
    if verify_telemetry_redaction({"task_prompt": req.task_prompt}, check_pii=True):
        violations.append("intake contains unredacted secret or PII patterns")
    normalized_targets: list[str] = []
    for raw_target in req.target_files:
        clean = str(raw_target).strip().replace("\\", "/")
        if not clean:
            continue
        resolved, err = resolve_confined_path(workspace, clean)
        if err is not None or resolved is None:
            violations.append(err or f"path escaped workspace: {clean}")
            continue
        rel = resolved.relative_to(workspace.resolve()).as_posix()
        parts = [part.lower() for part in Path(rel).parts]
        if ".git" in parts or (req.protect_catalogs and "catalogs" in parts):
            violations.append(f"protected path blocked by gate: {rel}")
            continue
        normalized_targets.append(rel)
    return not violations, violations, tuple(normalized_targets)


def _discover_ready_slots(
    models_catalog: Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    profiles_catalog: Mapping[str, Any],
    doctor_runner: DoctorRunner | None,
) -> tuple[list[str], set[str] | None]:
    doctor = dict(
        (doctor_runner or run_runtime_doctor)(
            models_catalog,
            secrets_catalog=secrets_catalog,
            onboarding_profiles=profiles_catalog,
        )
    )
    ready = [
        *[str(s) for s in (doctor.get("ready_local_slots") or ()) if str(s).strip()],
        *[str(s) for s in (doctor.get("ready_cloud_slots") or ()) if str(s).strip()],
    ]
    loaded: set[str] | None = None
    for rt in doctor.get("local_runtimes") or ():
        if isinstance(rt, Mapping) and isinstance(rt.get("loaded_models"), list):
            loaded = (loaded or set()) | {
                str(m).strip() for m in rt["loaded_models"] if str(m).strip()
            }
    return list(dict.fromkeys(ready)), loaded


def _find_slot_entry(models: Mapping[str, Any], slot_id: str) -> Mapping[str, Any] | None:
    raw_models = models.get("models", []) if isinstance(models, Mapping) else ()
    return next(
        (m for m in raw_models if isinstance(m, Mapping) and str(m.get("model_id")) == slot_id),
        None,
    )


def run_e2e_pipeline(  # noqa: PLR0913
    request: PipelineRequest,
    *,
    models_catalog: Mapping[str, Any] | None = None,
    harnesses_catalog: Mapping[str, Any] | None = None,
    routing_feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    admission_controller: TelemetryAdmissionController | None = None,
    doctor_runner: DoctorRunner | None = None,
    drafter_callback: DrafterCallback | None = None,
    verification_runner: VerificationRunner | None = None,
    checker_loop_runner: CheckerLoopRunner | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Execute the strictly dynamic SYS-001 end-to-end pipeline with atomic rollback guards."""
    started = time.monotonic()
    workspace = Path(request.workspace_root)
    cat_root = resolve_catalog_root(
        workspace, external_workspace=request.external_workspace, catalog_root=request.catalog_root
    )
    cat_dir = cat_root / "catalogs"
    before_fp = catalog_tree_fingerprint(cat_dir)

    stages = ["ingest", "gate"]
    gate_ok, violations, clean_targets = _pre_gate_intake(request, workspace)
    if not gate_ok:
        return assemble_pipeline_receipt(
            status="blocked",
            final_state="BLOCKED",
            stages_executed=stages,
            target_files=request.target_files,
            summary=f"Pre-execution gate blocked intake: {'; '.join(violations)}.",
            elapsed_ms=int((time.monotonic() - started) * 1000),
            cat_root=cat_root,
            cat_dir=cat_dir,
            before_fp=before_fp,
            golden_trajectory_id=request.golden_trajectory_id,
            violations=violations,
        )

    models = models_catalog or _load_json_catalog(cat_dir / "models.json")
    harnesses = harnesses_catalog or _load_json_catalog(cat_dir / "harnesses.json")
    secrets = _load_json_catalog(cat_dir / "secrets.json")
    profiles = _load_json_catalog(cat_dir / "onboarding_profiles.json")
    capabilities = _load_json_catalog(cat_dir / "model_capabilities.json")
    ready_slots, loaded_vram = _discover_ready_slots(models, secrets, profiles, doctor_runner)
    admission = admission_controller or TelemetryAdmissionController(
        governor=shared_governor(), loaded_local_models=loaded_vram
    )
    feedback = (
        dict(routing_feedback)
        if isinstance(routing_feedback, Mapping)
        else load_routing_feedback(request.routing_feedback_path)
    )
    route = select_pipeline_route(
        models_catalog=models,
        ready_slot_ids=ready_slots,
        admission=admission,
        harness_id=request.harness_id,
        task_class=request.task_class,
        task_domain=request.task_domain,
        stakes=request.stakes,
        feedback=feedback,
        analytics_db_path=request.analytics_db_path,
        model_capabilities=capabilities,
        onboarding_profiles=profiles,
        harnesses_catalog=harnesses,
        quota_state=quota_state,
        loaded_local_models=loaded_vram,
        now=now,
    )
    stages.append("route_admit")
    if not route.get("admitted") or not route.get("drafter_slot_id"):
        return assemble_pipeline_receipt(
            status="blocked",
            final_state="BLOCKED",
            stages_executed=stages,
            target_files=clean_targets,
            summary="Dynamic admission found zero eligible drafter slots; outbound calls skipped.",
            elapsed_ms=int((time.monotonic() - started) * 1000),
            cat_root=cat_root,
            cat_dir=cat_dir,
            before_fp=before_fp,
            golden_trajectory_id=request.golden_trajectory_id,
            routing_decision=route,
            admission_snapshot=admission.snapshot(),
            violations=["no_admitted_drafter_slot"],
        )

    drafter_id = str(route["drafter_slot_id"])
    reviewers = route.get("reviewers") or []
    checker_id = str(reviewers[0]["slot_id"]) if reviewers else None
    exec_started = time.monotonic()
    dogfood_result = run_dogfood_builder_loop(
        request.task_prompt,
        workspace,
        drafter_callback=drafter_callback,
        target_files=clean_targets,
        test_targets=request.test_targets,
        scoped_gates=request.scoped_gates,
        dry_run=request.dry_run,
        external_workspace=request.external_workspace,
        catalog_root=cat_root,
        trajectory_log_path=request.trajectory_log_path,
        harness_id=request.harness_id,
        stakes=request.stakes,
        protect_catalogs=request.protect_catalogs,
        verification_runner=verification_runner,
        checker_loop_runner=checker_loop_runner,
        drafter_slot_id=drafter_id,
        checker_slot_id=checker_id,
    )
    exec_ms = max(1, int((time.monotonic() - exec_started) * 1000))
    stages.append("execute_grade")
    exec_ok = str(dogfood_result.get("status") or "") in {"ready_for_approval", "dry_run_passed"}
    if (drafter_entry := _find_slot_entry(models, drafter_id)) is not None:
        admission.record_outcome(drafter_entry, latency_ms=exec_ms, succeeded=exec_ok)

    wh_fb = project_pipeline_warehouse(
        request.trajectory_log_path, request.analytics_db_path, cat_root
    )
    if not exec_ok:
        stages.append("rollback")
        final_state = "HALTED" if str(dogfood_result.get("status") or "") == "halted" else "BLOCKED"
        return assemble_pipeline_receipt(
            status="halted" if final_state == "HALTED" else "blocked",
            final_state=final_state,
            stages_executed=stages,
            target_files=clean_targets,
            summary=str(dogfood_result.get("summary") or "Execution rolled back cleanly."),
            elapsed_ms=int((time.monotonic() - started) * 1000),
            cat_root=cat_root,
            cat_dir=cat_dir,
            before_fp=before_fp,
            golden_trajectory_id=request.golden_trajectory_id,
            routing_decision=route,
            admission_snapshot=admission.snapshot(),
            execution=dogfood_result,
            warehouse_feedback=wh_fb,
        )

    stages.append("warehouse_feedback")
    pr_preview = promote_via_pr_boundary(
        PromotionRequest(
            workspace_root=workspace,
            branch_prefix="sys001/pipeline",
            title=f"feat: {request.task_prompt.strip()[:64]}",
            staged_paths=tuple(str(p) for p in (dogfood_result.get("changed_files") or ())),
            dry_run=True,
        )
    )
    stages.append("output")
    summary = (
        f"SYS-001 pipeline verified dynamically with drafter {drafter_id} "
        f"and {len(reviewers)} distinct-lineage reviewer(s); awaiting human merge approval."
    )
    return assemble_pipeline_receipt(
        status="ok",
        final_state="ADVANCED",
        stages_executed=stages,
        target_files=clean_targets,
        summary=summary,
        elapsed_ms=int((time.monotonic() - started) * 1000),
        cat_root=cat_root,
        cat_dir=cat_dir,
        before_fp=before_fp,
        golden_trajectory_id=request.golden_trajectory_id,
        routing_decision=route,
        admission_snapshot=admission.snapshot(),
        execution={**dogfood_result, "target_files": list(clean_targets)},
        warehouse_feedback=wh_fb,
        pr_boundary=pr_preview,
    )


__all__ = ["DoctorRunner", "PipelineRequest", "run_e2e_pipeline"]
