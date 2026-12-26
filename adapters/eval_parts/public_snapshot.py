"""Read-only redacted public snapshot exporter for ``docs/public_snapshot.json``."""

from __future__ import annotations

import ast
import json
import os
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.model_check_parts.reports import _ensure_safe_output_path
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values
from mprovenAI.harness.validate import load_schema, validate_payload

from .gate_ratchet_rollout import evaluate_shadow_gate_rollout
from .golden_trajectories import evaluate_golden_trajectory_suite
from .public_snapshot_eval import (
    find_public_snapshot_sanitization_violations,
    summarize_local_eval_artifacts,
)

PUBLIC_SNAPSHOT_SCHEMA_VERSION = "1.0.0"
DEFAULT_PUBLIC_SNAPSHOT_PATH = Path("docs/public_snapshot.json")
PUBLIC_SNAPSHOT_SCHEMA_PATH = Path("catalogs/schemas/public_snapshot.json")

_CATALOG_COUNT_SPECS: tuple[tuple[str, str, str], ...] = (
    ("gates", "gates.json", "gates"),
    ("skills", "skills.json", "skills"),
    ("tools", "tools.json", "tools"),
    ("models", "models.json", "models"),
    ("roles", "roles.json", "roles"),
    ("input_formats", "input_formats.json", "input_formats"),
    ("output_formats", "output_formats.json", "output_formats"),
)


def _resolve_git_commit_sha(workspace_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(workspace_root),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else "unknown"


def _local_slot_ids(entries: list[Mapping[str, Any]]) -> set[str]:
    return {
        str(e.get("model_id") or "").strip()
        for e in entries
        if str(e.get("privacy_tier") or "").strip() == "local_only"
        and str(e.get("model_id") or "").strip()
    }


def _compute_catalog_counts(
    catalogs_dir: Path,
) -> tuple[dict[str, int], int, set[str]]:
    counts: dict[str, int] = {}
    active_gates = 0
    local_slots: set[str] = set()
    for key, filename, coll_key in _CATALOG_COUNT_SPECS:
        payload, err = load_catalog_payload(catalogs_dir / filename)
        raw = payload.get(coll_key) if err is None and isinstance(payload, Mapping) else []
        entries = [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []
        counts[key] = len(entries)
        if key == "gates":
            active_gates = sum(1 for e in entries if str(e.get("status") or "") == "active")
        elif key == "models":
            local_slots = _local_slot_ids(entries)
    return counts, active_gates, local_slots


def _count_test_methods_in_file(path: Path) -> int:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return 0
    total = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            total += sum(
                1
                for item in node.body
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
                and item.name.startswith("test_")
            )
    return total


def _discover_unit_test_count(workspace_root: Path) -> int:
    tests_dir = workspace_root / "tests"
    if not tests_dir.is_dir():
        return 0
    return sum(_count_test_methods_in_file(path) for path in sorted(tests_dir.glob("test_*.py")))


def _evaluate_ci_guardrails(
    *, catalogs_dir: Path, workspace_root: Path
) -> tuple[int, int, int, int]:
    gt_passed = gt_total = gr_prom = gr_total = 0
    gt_path = catalogs_dir / "golden_trajectories.json"
    gt_schema = catalogs_dir / "schemas" / "golden_trajectory.json"
    if gt_path.is_file() and gt_schema.is_file():
        gt = evaluate_golden_trajectory_suite(
            split="all", catalog_path=gt_path, schema_path=gt_schema
        )
        gt_passed = int(gt.get("passed_trajectories") or 0)
        gt_total = int(gt.get("total_trajectories") or 0)
    eb_path = catalogs_dir / "eval_benchmarks.json"
    eb_schema = catalogs_dir / "schemas" / "eval_benchmarks.json"
    eb_present = eb_path.is_file() or eb_path.with_suffix("").is_dir()
    if eb_present and eb_schema.is_file() and gt_path.is_file() and gt_schema.is_file():
        gr = evaluate_shadow_gate_rollout(
            split="all",
            benchmarks_path=eb_path,
            benchmarks_schema_path=eb_schema,
            golden_catalog_path=gt_path,
            golden_schema_path=gt_schema,
            base_dir=workspace_root,
        )
        gr_prom = len(gr.get("promoted_gate_ids") or ())
        gr_total = int(gr.get("total_candidates") or 0)
    return gt_passed, gt_total, gr_prom, gr_total


def build_public_snapshot(  # noqa: PLR0913
    *,
    workspace_root: Path | str = Path("."),
    catalogs_dir: Path | str | None = None,
    ledger_dir: Path | str | None = None,
    commit_sha: str | None = None,
    pr_number: int | None = None,
    release_tag: str | None = None,
    coverage_pct: float | None = None,
    unit_test_count: int | None = None,
    generated_at_utc: str | None = None,
) -> dict[str, Any]:
    """Build a schema-validated, sanitized public status and verified eval snapshot."""
    root = Path(workspace_root)
    cat_dir = Path(catalogs_dir) if catalogs_dir is not None else (root / "catalogs")
    led_dir = Path(ledger_dir) if ledger_dir is not None else (root / "ledger")
    catalog_counts, active_gates, local_slots = _compute_catalog_counts(cat_dir)
    gt_passed, gt_total, gr_prom, gr_total = _evaluate_ci_guardrails(
        catalogs_dir=cat_dir, workspace_root=root
    )
    resolved_tests = (
        max(0, int(unit_test_count))
        if unit_test_count is not None
        else _discover_unit_test_count(root)
    )
    eval_summary = summarize_local_eval_artifacts(
        feedback_path=led_dir / "routing_feedback.json",
        traces_path=led_dir / "eval_traces.jsonl",
        sqlite_path=led_dir / "analytics" / "eval_warehouse.sqlite",
        local_slots=local_slots,
    )
    ts = (
        generated_at_utc.strip()
        if isinstance(generated_at_utc, str) and generated_at_utc.strip()
        else datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    sha = (
        commit_sha.strip()
        if isinstance(commit_sha, str) and commit_sha.strip()
        else _resolve_git_commit_sha(root)
    )
    snapshot: dict[str, Any] = {
        "schema_version": PUBLIC_SNAPSHOT_SCHEMA_VERSION,
        "generated_at_utc": ts,
        "commit_sha": sha,
        "pr_number": int(pr_number) if pr_number is not None else None,
        "release_tag": (
            release_tag.strip() if isinstance(release_tag, str) and release_tag.strip() else None
        ),
        "ci_surface": {
            "deterministic_gate_count": active_gates,
            "unit_test_count": resolved_tests,
            "coverage_pct": round(float(coverage_pct), 2) if coverage_pct is not None else None,
            "golden_trajectories_passed": gt_passed,
            "golden_trajectories_total": gt_total,
            "gate_ratchet_promotable": gr_prom,
            "gate_ratchet_total": gr_total,
        },
        "catalog_counts": catalog_counts,
        "verified_eval_summary": eval_summary,
    }
    return dict(redact_payload_values(snapshot, redact_pii=True))


def export_public_snapshot(  # noqa: PLR0913
    output_path: Path | str = DEFAULT_PUBLIC_SNAPSHOT_PATH,
    *,
    workspace_root: Path | str = Path("."),
    catalogs_dir: Path | str | None = None,
    ledger_dir: Path | str | None = None,
    schema_path: Path | str | None = None,
    commit_sha: str | None = None,
    pr_number: int | None = None,
    release_tag: str | None = None,
    coverage_pct: float | None = None,
    unit_test_count: int | None = None,
    generated_at_utc: str | None = None,
    snapshot_override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate, sanitize, and atomically write ``docs/public_snapshot.json``."""
    root = Path(workspace_root)
    cat_dir = Path(catalogs_dir) if catalogs_dir is not None else (root / "catalogs")
    target = _ensure_safe_output_path(output_path, catalogs_dir=cat_dir)
    snapshot = (
        dict(snapshot_override)
        if isinstance(snapshot_override, Mapping)
        else build_public_snapshot(
            workspace_root=root,
            catalogs_dir=cat_dir,
            ledger_dir=ledger_dir,
            commit_sha=commit_sha,
            pr_number=pr_number,
            release_tag=release_tag,
            coverage_pct=coverage_pct,
            unit_test_count=unit_test_count,
            generated_at_utc=generated_at_utc,
        )
    )
    resolved_schema = (
        Path(schema_path)
        if schema_path is not None
        else (cat_dir / "schemas" / "public_snapshot.json")
    )
    if not resolved_schema.is_file():
        resolved_schema = PUBLIC_SNAPSHOT_SCHEMA_PATH
    if schema_errors := validate_payload(snapshot, load_schema(resolved_schema)):
        raise ValueError(f"public snapshot schema validation failed: {schema_errors}")
    if violations := find_public_snapshot_sanitization_violations(snapshot):
        raise ValueError(f"public snapshot sanitization blocked export: {violations}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return {
        "status": "ok",
        "snapshot_path": target.as_posix(),
        "catalogs_mutated": False,
        "snapshot": snapshot,
    }


def add_public_snapshot_args(parser: Any) -> None:
    """Register ``--export-public-snapshot`` flags on the ``eval_sweep`` CLI parser."""
    parser.add_argument(
        "--export-public-snapshot",
        action="store_true",
        help="Export redacted, schema-validated docs/public_snapshot.json read-only.",
    )
    parser.add_argument(
        "--snapshot-out",
        default=str(DEFAULT_PUBLIC_SNAPSHOT_PATH),
        help="Output path outside catalogs/ for --export-public-snapshot.",
    )
    parser.add_argument("--commit-sha", default=None, help="Optional commit SHA metadata.")
    parser.add_argument("--pr-number", type=int, default=None, help="Optional PR number metadata.")
    parser.add_argument("--release-tag", default=None, help="Optional release tag metadata.")
    parser.add_argument(
        "--coverage-pct", type=float, default=None, help="Optional verified coverage percentage."
    )
    parser.add_argument(
        "--unit-test-count", type=int, default=None, help="Optional verified unit test count."
    )


def handle_public_snapshot_cli(args: Any, *, catalogs_dir: Path | None = None) -> int:
    """Execute ``python -m adapters.eval_sweep --export-public-snapshot``."""
    result = export_public_snapshot(
        output_path=str(getattr(args, "snapshot_out", DEFAULT_PUBLIC_SNAPSHOT_PATH)),
        catalogs_dir=catalogs_dir,
        commit_sha=getattr(args, "commit_sha", None),
        pr_number=getattr(args, "pr_number", None),
        release_tag=getattr(args, "release_tag", None),
        coverage_pct=getattr(args, "coverage_pct", None),
        unit_test_count=getattr(args, "unit_test_count", None),
    )
    if getattr(args, "json_output", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        snap = result["snapshot"]
        ci = snap["ci_surface"]
        counts = snap["catalog_counts"]
        print(
            f"Exported sanitized public snapshot -> {result['snapshot_path']} "
            f"(gates={ci['deterministic_gate_count']}, tests={ci['unit_test_count']}, "
            f"models={counts['models']}, skills={counts['skills']}, catalogs_mutated=False)"
        )
    return 0


__all__ = [
    "DEFAULT_PUBLIC_SNAPSHOT_PATH",
    "PUBLIC_SNAPSHOT_SCHEMA_PATH",
    "PUBLIC_SNAPSHOT_SCHEMA_VERSION",
    "add_public_snapshot_args",
    "build_public_snapshot",
    "export_public_snapshot",
    "find_public_snapshot_sanitization_violations",
    "handle_public_snapshot_cli",
]
