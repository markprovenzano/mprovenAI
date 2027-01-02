"""Sanitized public snapshot export and eval-trace metrics aggregation."""

from __future__ import annotations

import ast
import json
import os
import re
import sqlite3
import statistics
import subprocess
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.eval_parts.benchmarks.gate_ratchet_rollout import evaluate_shadow_gate_rollout
from adapters.eval_parts.benchmarks.golden_trajectories import evaluate_golden_trajectory_suite
from adapters.eval_parts.canaries.verifier_bias import calibrate_verifier_bias
from adapters.eval_parts.scoring.metrics import trajectory_to_run_record
from adapters.model_check_parts.reports import _ensure_safe_output_path
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values, verify_telemetry_redaction
from mprovenAI.harness.validate import load_schema, validate_payload

_WINDOWS_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\|[A-Za-z]:/(?:Users|home|dev|Windows)/")

_UNIX_HOME_PATH_RE = re.compile(r"(?:^|[\s\"'(=])/(?:Users|home)/[^\s\"')]+")

_GDRIVE_RE = re.compile(
    r"docs\.google\.com|drive\.google\.com|googleapis\.com/drive|"
    r"service_account_file|document_id|1[A-Za-z0-9_-]{32,}",
    re.IGNORECASE,
)

_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|"
    r"AIza[A-Za-z0-9_-]{20,}|nvapi-[A-Za-z0-9_-]{12,}|gsk_[A-Za-z0-9]{12,}|"
    r"BW_SESSION|Bearer\s+[A-Za-z0-9._-]{16,})|-----BEGIN\s+[A-Z ]+PRIVATE KEY-----"
)

_MAX_HIGHLIGHTS = 5

_VALID_VERDICT_STATUSES: frozenset[str] = frozenset(
    {
        "agreed",
        "disagreement_flagged",
        "approved",
        "changes_requested",
        "reviewed",
        "committed",
        "ok",
        "valid",
    }
)

_RateSeries = tuple[list[float], list[float], list[float], list[float]]


def _empty_rate_series() -> _RateSeries:
    return [], [], [], []


def _iter_strings(obj: Any, path: str = "$") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, str):
        found.append((path, obj))
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            found.append((f"{path}.<key>", str(k)))
            found.extend(_iter_strings(v, f"{path}.{k}"))
    elif isinstance(obj, list | tuple):
        for idx, item in enumerate(obj):
            found.extend(_iter_strings(item, f"{path}[{idx}]"))
    return found


def find_public_snapshot_sanitization_violations(payload: Mapping[str, Any]) -> list[str]:
    """Fail closed when any local path, Drive link/ID, secret token, or PII appears in snapshot."""
    violations: list[str] = [
        f"redaction:{hit}" for hit in verify_telemetry_redaction(dict(payload), check_pii=True)
    ]
    for loc, text in _iter_strings(payload):
        if _WINDOWS_PATH_RE.search(text):
            violations.append(f"{loc}: local Windows path blocked")
        if _UNIX_HOME_PATH_RE.search(text):
            violations.append(f"{loc}: local Unix home path blocked")
        if _GDRIVE_RE.search(text):
            violations.append(f"{loc}: Google Drive URL or identifier blocked")
        if _SECRET_TOKEN_RE.search(text):
            violations.append(f"{loc}: secret token pattern blocked")
    return sorted(dict.fromkeys(violations))


def _load_json_mapping(path: Path | None) -> Mapping[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _load_trace_runs(trace_path: Path | None) -> tuple[list[dict[str, Any]], float, int]:
    if trace_path is None or not trace_path.is_file():
        return [], 0.0, 0
    runs: list[dict[str, Any]] = []
    spend = 0.0
    http_429 = 0
    for raw in trace_path.read_text(encoding="utf-8").splitlines():
        if not (line := raw.strip()):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, Mapping):
            continue
        run = trajectory_to_run_record(rec)
        runs.append(run)
        cost = rec.get("estimated_cost_usd")
        if isinstance(cost, int | float) and not isinstance(cost, bool) and cost > 0:
            spend += float(cost)
        if run.get("rate_limited"):
            http_429 += 1
    return runs, round(spend, 6), http_429


def _connect_sqlite_ro(sqlite_path: Path | None) -> sqlite3.Connection | None:
    if sqlite_path is None or not sqlite_path.is_file():
        return None
    try:
        return sqlite3.connect(f"{sqlite_path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None


def _positive_float(val: Any) -> float | None:
    if isinstance(val, int | float) and not isinstance(val, bool) and float(val) > 0:
        return float(val)
    return None


def _query_fact_trials(
    conn: sqlite3.Connection, local_slots: set[str]
) -> tuple[int, float, int, _RateSeries]:
    totals = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(cost_usd), 0.0), "
        "SUM(CASE WHEN infra_fault_class = 'rate_limit_exceeded' THEN 1 ELSE 0 END) "
        "FROM fact_trials"
    ).fetchone()
    db_runs = int(totals[0] or 0) if totals else 0
    db_spend = round(max(0.0, float(totals[1] or 0.0)), 6) if totals else 0.0
    db_429 = int(totals[2] or 0) if totals else 0
    rows = conn.execute(
        "SELECT m.slot_id, t.passed, t.total_latency_ms, t.verdict_status "
        "FROM fact_trials t JOIN dim_models m ON m.model_sk = t.model_sk "
        "WHERE COALESCE(t.is_infra_fault, 0) = 0 "
        "AND COALESCE(t.is_capability_trial, 1) = 1 "
        "AND COALESCE(t.excluded_from_capability, 0) = 0"
    ).fetchall()
    cloud_r, local_r, verd_r, lats = _empty_rate_series()
    for raw_slot, raw_passed, raw_lat, raw_verdict in rows:
        sid = str(raw_slot or "").strip()
        if not sid or sid == "unspecified":
            continue
        ok_v = 1.0 if int(raw_passed or 0) == 1 else 0.0
        (local_r if _is_local_slot(sid, local_slots) else cloud_r).append(ok_v)
        verd_r.append(
            1.0 if str(raw_verdict or "").strip().lower() in _VALID_VERDICT_STATUSES else 0.0
        )
        if ok_v > 0 and (lat := _positive_float(raw_lat)) is not None:
            lats.append(lat)
    return db_runs, db_spend, db_429, (cloud_r, local_r, verd_r, lats)


def _query_dossier_view(
    conn: sqlite3.Connection, local_slots: set[str]
) -> tuple[int, float, int, _RateSeries]:
    rows = conn.execute(
        "SELECT slot_id, trial_count, pass_rate, p50_latency_ms, "
        "COALESCE(total_cost_usd, 0.0), COALESCE(infra_fault_count, 0) "
        "FROM v_model_behavior_dossier"
    ).fetchall()
    db_runs, db_spend = 0, 0.0
    cloud_r, local_r, _, lats = _empty_rate_series()
    for raw_slot, raw_cnt, raw_pr, raw_p50, raw_cost, raw_infra in rows:
        sid, cnt = str(raw_slot or "").strip(), max(0, int(raw_cnt or 0))
        db_runs += cnt + max(0, int(raw_infra or 0))
        db_spend += max(0.0, float(raw_cost or 0.0))
        if not sid or sid == "unspecified" or cnt <= 0:
            continue
        if isinstance(raw_pr, int | float) and not isinstance(raw_pr, bool):
            (local_r if _is_local_slot(sid, local_slots) else cloud_r).extend([float(raw_pr)] * cnt)
        if (lat := _positive_float(raw_p50)) is not None:
            lats.append(lat)
    return db_runs, round(db_spend, 6), 0, (cloud_r, local_r, [], lats)


def _load_sqlite_summary(
    sqlite_path: Path | None, local_slots: set[str]
) -> tuple[int, float, int, _RateSeries]:
    empty: _RateSeries = ([], [], [], [])
    if (conn := _connect_sqlite_ro(sqlite_path)) is None:
        return 0, 0.0, 0, empty
    try:
        objs = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
        }
        if {"fact_trials", "dim_models"} <= objs:
            return _query_fact_trials(conn, local_slots)
        if "v_model_behavior_dossier" in objs:
            return _query_dossier_view(conn, local_slots)
        return 0, 0.0, 0, empty
    except sqlite3.Error:
        return 0, 0.0, 0, empty
    finally:
        conn.close()


def _is_local_slot(slot_id: str, local_slots: set[str]) -> bool:
    base = slot_id.split("[", 1)[0].strip()
    return base in local_slots or base.startswith("local_")


def _rates_from_outcomes(outcomes: Mapping[str, Any], local_slots: set[str]) -> _RateSeries:
    cloud_rates, local_rates, verdict_rates, latencies = _empty_rate_series()
    for sid, row in outcomes.items():
        if not isinstance(row, Mapping) or int(row.get("sample_count") or 0) <= 0:
            continue
        pr = row.get("pass_rate")
        if isinstance(pr, int | float) and not isinstance(pr, bool):
            (local_rates if _is_local_slot(str(sid), local_slots) else cloud_rates).append(
                float(pr)
            )
        vr = row.get("verdict_compliance_rate")
        if isinstance(vr, int | float) and not isinstance(vr, bool):
            verdict_rates.append(float(vr))
        if (lat := _positive_float(row.get("median_latency_ms"))) is not None:
            latencies.append(lat)
    return cloud_rates, local_rates, verdict_rates, latencies


def _rates_from_runs(runs: Sequence[Mapping[str, Any]], local_slots: set[str]) -> _RateSeries:
    cloud_rates, local_rates, verdict_rates, latencies = _empty_rate_series()
    for run in runs:
        if run.get("infra_fault"):
            continue
        ok_v = 1.0 if run.get("status") == "ok" else 0.0
        sid = str(run.get("slot_id") or "")
        (local_rates if _is_local_slot(sid, local_slots) else cloud_rates).append(ok_v)
        verdict_rates.append(1.0 if run.get("verdict_valid") else 0.0)
        if ok_v > 0 and (lat := _positive_float(run.get("latency_ms"))) is not None:
            latencies.append(lat)
    return cloud_rates, local_rates, verdict_rates, latencies


def _slot_split_pass_rates(
    db_rates: _RateSeries,
    runs: Sequence[Mapping[str, Any]],
    feedback: Mapping[str, Any],
    local_slots: set[str],
) -> tuple[float | None, float | None, float | None, float | None]:
    outcomes = feedback.get("slot_outcomes")
    if db_rates[0] or db_rates[1]:
        cloud_rates, local_rates, verdict_rates, latencies = db_rates
    elif runs:
        cloud_rates, local_rates, verdict_rates, latencies = _rates_from_runs(runs, local_slots)
    elif isinstance(outcomes, Mapping) and outcomes:
        cloud_rates, local_rates, verdict_rates, latencies = _rates_from_outcomes(
            outcomes, local_slots
        )
    else:
        cloud_rates, local_rates, verdict_rates, latencies = [], [], [], []
    cloud_p = round(sum(cloud_rates) / len(cloud_rates), 4) if cloud_rates else None
    local_p = round(sum(local_rates) / len(local_rates), 4) if local_rates else None
    med_ms = round(float(statistics.median(latencies)), 1) if latencies else None
    verd_p = round(sum(verdict_rates) / len(verdict_rates), 4) if verdict_rates else None
    return cloud_p, local_p, med_ms, verd_p


def _skill_lift_highlights(feedback: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = feedback.get("recommended_skill_bindings")
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for row in raw:
        if not isinstance(row, Mapping):
            continue
        slot_id = str(row.get("slot_id") or "").strip()
        skills = [str(s).strip() for s in (row.get("skill_ids") or ()) if str(s).strip()]
        delta = row.get("skill_lift_delta")
        if not slot_id or not isinstance(delta, int | float) or isinstance(delta, bool):
            continue
        items.append(
            {
                "slot_id": slot_id,
                "skill_ids": skills,
                "skill_lift_delta": round(float(delta), 4),
                "binding_status": str(row.get("binding_status") or "evaluated").strip(),
                "matched_pair_count": max(0, int(row.get("matched_pair_count") or 0)),
            }
        )
    items.sort(key=lambda r: (-abs(float(r["skill_lift_delta"])), r["slot_id"]))
    return items[:_MAX_HIGHLIGHTS]


def summarize_local_eval_artifacts(  # noqa: PLR0913
    *,
    feedback_path: Path | None,
    traces_path: Path | None,
    sqlite_path: Path | None,
    local_slots: set[str],
) -> dict[str, Any]:
    """Read local ledger artifacts read-only into the redacted ``verified_eval_summary`` block."""
    feedback = _load_json_mapping(feedback_path)
    runs, trace_spend, trace_429 = _load_trace_runs(traces_path)
    db_runs, db_spend, db_429, db_rates = _load_sqlite_summary(sqlite_path, local_slots)
    fb_usage = feedback.get("observed_usage")
    fb_runs = int(fb_usage.get("total_requests") or 0) if isinstance(fb_usage, Mapping) else 0
    fb_outcomes = feedback.get("slot_outcomes")
    fb_429 = (
        sum(
            int(row.get("rate_limit_hits") or 0)
            for row in fb_outcomes.values()
            if isinstance(row, Mapping)
        )
        if isinstance(fb_outcomes, Mapping)
        else 0
    )
    verified_runs = max(db_runs, len(runs), fb_runs)
    api_spend = round(max(db_spend, trace_spend), 6)
    http_429 = max(db_429, trace_429, fb_429)
    cloud_p, local_p, med_ms, verd_p = _slot_split_pass_rates(db_rates, runs, feedback, local_slots)
    if runs:
        vb = calibrate_verifier_bias(runs)
        vb_status = (
            "insufficient_data"
            if int(vb.get("sample_count") or 0) == 0
            else str(vb.get("status") or "calibrated")
        )
        vb_findings = [str(f) for f in (vb.get("findings") or ()) if str(f).strip()]
    else:
        vb_status, vb_findings = "absent", []
    return {
        "verified_runs_total": verified_runs,
        "api_spend_usd": api_spend,
        "http_429_count": http_429,
        "catalogs_mutated": False,
        "cloud_pass_rate": cloud_p,
        "local_pass_rate": local_p,
        "median_latency_ms": med_ms,
        "audit_verdict_compliance_rate": verd_p,
        "top_skill_lift_highlights": _skill_lift_highlights(feedback),
        "verifier_bias_status": vb_status,
        "verifier_bias_findings": vb_findings,
    }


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
    out = proc.stdout.strip()
    return out if proc.returncode == 0 and out else "unknown"


def _local_slot_ids(entries: list[Mapping[str, Any]]) -> set[str]:
    return {
        sid
        for e in entries
        if str(e.get("privacy_tier") or "").strip() == "local_only"
        and (sid := str(e.get("model_id") or "").strip())
    }


def _compute_catalog_counts(catalogs_dir: Path) -> tuple[dict[str, int], int, set[str]]:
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
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        for item in node.body
        if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
        and item.name.startswith("test_")
    )


def _discover_unit_test_count(workspace_root: Path) -> int:
    tests_dir = workspace_root / "tests"
    if not tests_dir.is_dir():
        return 0
    return sum(_count_test_methods_in_file(p) for p in sorted(tests_dir.glob("test_*.py")))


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


def _opt_str(value: str | None) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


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
    ts = _opt_str(generated_at_utc) or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sha = _opt_str(commit_sha) or _resolve_git_commit_sha(root)
    snapshot: dict[str, Any] = {
        "schema_version": PUBLIC_SNAPSHOT_SCHEMA_VERSION,
        "generated_at_utc": ts,
        "commit_sha": sha,
        "pr_number": int(pr_number) if pr_number is not None else None,
        "release_tag": _opt_str(release_tag),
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


def _preserve_prior_metadata(
    snapshot: dict[str, Any],
    prior: Mapping[str, Any],
    *,
    coverage_pct: float | None,
    release_tag: str | None,
) -> None:
    if coverage_pct is None and isinstance(prior_ci := prior.get("ci_surface"), Mapping):
        raw_cov = prior_ci.get("coverage_pct")
        if isinstance(raw_cov, int | float) and not isinstance(raw_cov, bool):
            snapshot["ci_surface"]["coverage_pct"] = round(float(raw_cov), 2)
    if release_tag is None and (prior_tag := _opt_str(prior.get("release_tag"))):
        snapshot["release_tag"] = prior_tag


def _preserve_existing_eval_summary(
    snapshot: dict[str, Any],
    target: Path,
    *,
    coverage_pct: float | None = None,
    release_tag: str | None = None,
) -> bool:
    """Keep prior eval summary, coverage_pct, and release_tag when omitted or empty."""
    if not target.is_file():
        return False
    try:
        prior = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(prior, Mapping):
        return False
    _preserve_prior_metadata(snapshot, prior, coverage_pct=coverage_pct, release_tag=release_tag)
    current = snapshot.get("verified_eval_summary")
    if isinstance(current, Mapping) and int(current.get("verified_runs_total") or 0) > 0:
        return False
    prior_eval = prior.get("verified_eval_summary")
    if not isinstance(prior_eval, Mapping) or int(prior_eval.get("verified_runs_total") or 0) <= 0:
        return False
    snapshot["verified_eval_summary"] = dict(
        redact_payload_values(dict(prior_eval), redact_pii=True)
    )
    return True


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
    preserve_eval_summary_if_empty: bool = False,
) -> dict[str, Any]:
    """Validate, sanitize, and atomically write ``docs/public_snapshot.json``."""
    root = Path(workspace_root)
    cat_dir = Path(catalogs_dir) if catalogs_dir is not None else (root / "catalogs")
    target = _ensure_safe_output_path(output_path, catalogs_dir=cat_dir)
    if isinstance(snapshot_override, Mapping):
        snapshot = dict(snapshot_override)
    else:
        snapshot = build_public_snapshot(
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
    eval_preserved = preserve_eval_summary_if_empty and _preserve_existing_eval_summary(
        snapshot, target, coverage_pct=coverage_pct, release_tag=release_tag
    )
    resolved_schema = (
        Path(schema_path) if schema_path is not None else (cat_dir / "schemas/public_snapshot.json")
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
        "eval_summary_preserved": eval_preserved,
        "snapshot": snapshot,
    }


def add_public_snapshot_args(parser: Any) -> None:
    """Register ``--export-public-snapshot`` flags on the ``eval_sweep`` CLI parser."""
    specs: tuple[tuple[str, dict[str, Any]], ...] = (
        ("--export-public-snapshot", {"action": "store_true", "help": "Export public snapshot."}),
        ("--snapshot-out", {"default": str(DEFAULT_PUBLIC_SNAPSHOT_PATH), "help": "Output path."}),
        (
            "--preserve-eval-summary-if-empty",
            {"action": "store_true", "help": "Preserve prior eval summary & release/coverage."},
        ),
        ("--commit-sha", {"default": None, "help": "Optional commit SHA metadata."}),
        ("--pr-number", {"type": int, "default": None, "help": "Optional PR number metadata."}),
        ("--release-tag", {"default": None, "help": "Optional release tag metadata."}),
        ("--coverage-pct", {"type": float, "default": None, "help": "Optional coverage %."}),
        ("--unit-test-count", {"type": int, "default": None, "help": "Optional test count."}),
    )
    for flag, kwargs in specs:
        parser.add_argument(flag, **kwargs)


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
        preserve_eval_summary_if_empty=bool(getattr(args, "preserve_eval_summary_if_empty", False)),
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
    "summarize_local_eval_artifacts",
]
