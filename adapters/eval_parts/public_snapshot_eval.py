"""Read-only local ledger summarization and sanitization checks for public snapshots."""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.metrics import trajectory_to_run_record
from adapters.eval_parts.verifier_bias import calibrate_verifier_bias
from mprovenAI.harness.runtime_policy import verify_telemetry_redaction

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


__all__ = [
    "find_public_snapshot_sanitization_violations",
    "summarize_local_eval_artifacts",
]
