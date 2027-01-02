"""Receipt formatting, catalog immutability fingerprinting, and golden trace synthesis."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.runtime_policy import redact_payload_values


def catalog_tree_fingerprint(catalogs_dir: Path) -> str:
    """Compute a deterministic SHA-256 fingerprint over all JSON files under ``catalogs_dir``."""
    if not catalogs_dir.is_dir():
        return ""
    digest = hashlib.sha256()
    for path in sorted(catalogs_dir.rglob("*.json")):
        if not path.is_file():
            continue
        rel = path.relative_to(catalogs_dir).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _extract_tool_names(execution: Mapping[str, Any]) -> list[str]:
    tools: list[str] = []
    if execution.get("target_files") or execution.get("context_loaded"):
        tools.append("mcp-workspace-reader")
    verif = execution.get("verification")
    if isinstance(verif, Mapping):
        for receipt in verif.get("tool_receipts") or ():
            if isinstance(receipt, Mapping) and (tid := str(receipt.get("tool_id") or "").strip()):
                tools.append(tid)
        if verif.get("status"):
            tools.append("sandboxed_command_runner")
    return list(dict.fromkeys(tools))


def _count_diff_lines(diff_summary: str) -> int:
    if not diff_summary:
        return 0
    return sum(
        1
        for line in diff_summary.splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    )


def _budget_usage_totals(execution: Mapping[str, Any]) -> tuple[int, float]:
    """Extract normalized token and cost totals from execution budget guardrails."""
    budget = execution.get("budget_guardrails")
    usage = budget.get("usage") if isinstance(budget, Mapping) else None
    if not isinstance(usage, Mapping):
        return 0, 0.0
    return int(usage.get("total_tokens_used") or 0), float(usage.get("estimated_cost_usd") or 0.0)


def build_pipeline_golden_trace(  # noqa: PLR0913
    *,
    stages_executed: Sequence[str],
    final_state: str,
    target_files: Sequence[str],
    execution: Mapping[str, Any],
    summary_text: str,
    elapsed_ms: int,
) -> dict[str, Any]:
    """Build a normalized golden-trajectory trace from one SYS-001 pipeline execution."""
    advanced = final_state == "ADVANCED"
    changed_files = [
        str(p) for p in (execution.get("changed_files") or ()) if advanced and str(p).strip()
    ]
    diff_lines = _count_diff_lines(str(execution.get("diff_summary") or "")) if advanced else 0
    changed_lines = max(len(changed_files), diff_lines) if changed_files else 0
    total_tokens, cost_usd = _budget_usage_totals(execution)
    return {
        "tool_calls": _extract_tool_names(execution),
        "retrieved_context": {
            "paths": [str(p) for p in target_files if str(p).strip()],
            "projection_tokens": max(0, int(execution.get("projection_tokens") or 0)),
        },
        "state_transitions": [*stages_executed, final_state],
        "final_diff": {
            "touched_files": changed_files,
            "changed_lines": changed_lines,
        },
        "telemetry_summary": summary_text,
        "budget": {
            "total_tokens": total_tokens,
            "cost_usd": round(cost_usd, 6),
            "wall_clock_ms": max(0, int(elapsed_ms)),
        },
        "final_state": final_state,
    }


def evaluate_pipeline_golden_contract(
    cat_root: Path, trace: Mapping[str, Any], explicit_id: str | None, final_state: str
) -> dict[str, Any] | None:
    """Evaluate a normalized SYS-001 trace against its matching golden trajectory contract."""
    from adapters.eval_parts.benchmarks.golden_trajectories import (  # noqa: PLC0415
        evaluate_golden_trajectory,
        load_golden_trajectories,
    )

    gt_path = cat_root / "catalogs" / "golden_trajectories.json"
    schema_path = cat_root / "catalogs" / "schemas" / "golden_trajectory.json"
    if not gt_path.is_file() or not schema_path.is_file():
        return None
    target_id = explicit_id or (
        "sys_001_pipeline_e2e_advanced"
        if final_state == "ADVANCED"
        else "sys_001_pipeline_e2e_rollback_blocked"
    )
    catalog = load_golden_trajectories(gt_path, schema_path)
    spec = next(
        (
            item
            for item in catalog.get("trajectories") or ()
            if isinstance(item, Mapping) and str(item.get("trajectory_id") or "") == target_id
        ),
        None,
    )
    return evaluate_golden_trajectory(spec, trace) if spec is not None else None


def project_pipeline_warehouse(
    trajectory_log_path: Path | None,
    analytics_db_path: Path | None,
    cat_root: Path,
) -> dict[str, Any]:
    """Project appended RL trajectories into the derived SQLite eval warehouse when configured."""
    from adapters.analytics_parts.project import project_eval_analytics  # noqa: PLC0415

    projected = False
    proj_summary: dict[str, Any] | None = None
    if (
        analytics_db_path is not None
        and trajectory_log_path is not None
        and trajectory_log_path.is_file()
    ):
        proj_summary = project_eval_analytics(
            trajectory_input=trajectory_log_path,
            analytics_db=analytics_db_path,
            catalogs_dir=cat_root / "catalogs",
        )
        projected = True
    return {
        "trajectory_log_path": str(trajectory_log_path) if trajectory_log_path else None,
        "analytics_db_path": str(analytics_db_path) if analytics_db_path else None,
        "analytics_projected": projected,
        "analytics_summary": proj_summary,
    }


def assemble_pipeline_receipt(  # noqa: PLR0913
    *,
    status: str,
    final_state: str,
    stages_executed: Sequence[str],
    target_files: Sequence[str],
    summary: str,
    elapsed_ms: int,
    cat_root: Path,
    cat_dir: Path,
    before_fp: str,
    golden_trajectory_id: str | None = None,
    routing_decision: Mapping[str, Any] | None = None,
    admission_snapshot: Mapping[str, Any] | None = None,
    execution: Mapping[str, Any] | None = None,
    warehouse_feedback: Mapping[str, Any] | None = None,
    pr_boundary: Mapping[str, Any] | None = None,
    violations: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build one redacted SYS-001 pipeline receipt with golden evaluation and immutability check."""
    trace = build_pipeline_golden_trace(
        stages_executed=stages_executed,
        final_state=final_state,
        target_files=target_files,
        execution=execution or {},
        summary_text=summary,
        elapsed_ms=elapsed_ms,
    )
    golden = evaluate_pipeline_golden_contract(cat_root, trace, golden_trajectory_id, final_state)
    mutated = bool(before_fp and catalog_tree_fingerprint(cat_dir) != before_fp)
    payload: dict[str, Any] = {
        "status": status,
        "final_state": final_state,
        "stages_executed": list(stages_executed),
        "routing_decision": (
            dict(routing_decision) if isinstance(routing_decision, Mapping) else None
        ),
        "admission_snapshot": (
            dict(admission_snapshot) if isinstance(admission_snapshot, Mapping) else None
        ),
        "execution": dict(execution) if isinstance(execution, Mapping) else None,
        "warehouse_feedback": (
            dict(warehouse_feedback) if isinstance(warehouse_feedback, Mapping) else None
        ),
        "golden_trajectory_trace": trace,
        "golden_trajectory_evaluation": golden,
        "pr_boundary": dict(pr_boundary) if isinstance(pr_boundary, Mapping) else None,
        "catalogs_mutated": mutated,
        "elapsed_ms": max(0, int(elapsed_ms)),
        "summary": summary,
    }
    if violations:
        payload["violations"] = list(violations)
    return dict(redact_payload_values(payload, redact_pii=True))


def format_pipeline_summary(receipt: Mapping[str, Any]) -> str:
    """Render one compact affirmative plain-English summary card for a SYS-001 pipeline run."""
    redacted = dict(redact_payload_values(dict(receipt), redact_pii=True))
    route = redacted.get("routing_decision") or {}
    drafter = route.get("drafter_slot_id") or "none"
    reviewers = route.get("reviewers") or []
    rev_labels = ", ".join(
        str(r.get("slot_id") or "?") for r in reviewers if isinstance(r, Mapping)
    )
    stages = " -> ".join(str(s) for s in (redacted.get("stages_executed") or ()))
    status_val = redacted.get("status", "unknown")
    final_val = redacted.get("final_state", "BLOCKED")
    lines = [
        "=== mprovenAI SYS-001 End-to-End Pipeline ===",
        f"Status: {status_val} | Final state: {final_val}",
        f"Stages: {stages}",
        f"Drafter: {drafter} | Reviewers: {rev_labels or 'none'}",
        f"Catalogs mutated: {bool(redacted.get('catalogs_mutated', False))}",
        str(redacted.get("summary") or "Pipeline run completed."),
    ]
    return "\n".join(lines)


__all__ = [
    "assemble_pipeline_receipt",
    "build_pipeline_golden_trace",
    "catalog_tree_fingerprint",
    "evaluate_pipeline_golden_contract",
    "format_pipeline_summary",
    "project_pipeline_warehouse",
]
