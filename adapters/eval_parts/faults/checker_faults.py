"""Checker-fault attribution and AuditVerdict validity helpers for eval metrics."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.eval_parts.infra_fault_constants import CHECKER_INFRA_IDS
from adapters.model_check_parts.verdict import validate_audit_verdict


def _strip_checker_prefix(fid: str) -> str:
    return fid[8:] if fid.startswith("checker:") else fid


def gates_only_diversity_block(gates: Mapping[str, Any]) -> bool:
    """Return True when deterministic gates passed or only blocked checker pairing diversity."""
    if not gates or bool(gates.get("passed", True)):
        return True
    hits = gates.get("hits")
    if isinstance(hits, list) and hits:
        return all(
            isinstance(h, Mapping) and str(h.get("gate_id") or "") == "distinct_model_family_gate"
            for h in hits
        )
    fids = [str(f).strip() for f in (gates.get("failure_ids") or ()) if str(f).strip()]
    return bool(fids) and all(f == "distinct_model_family_violation" for f in fids)


def _is_legacy_checker_only_trace(
    record: Mapping[str, Any],
    ce: Mapping[str, Any],
    fids: list[str],
    checker_infra_ids: frozenset[str],
) -> bool:
    raw_out = record.get("output_tokens")
    out_tok = (
        int(raw_out) if isinstance(raw_out, int | float) and not isinstance(raw_out, bool) else 0
    )
    d_lat = int(ce.get("drafter_latency_ms") or record.get("latency_ms") or 0)
    c_lat = ce.get("checker_latency_ms")
    c_zero = isinstance(c_lat, int | float) and not isinstance(c_lat, bool) and c_lat == 0
    gate_hits = [str(g).strip() for g in (ce.get("gate_hits") or ()) if str(g).strip()]
    gates_ok = bool(ce.get("gate_passed", False)) or (
        bool(gate_hits) and all(g == "distinct_model_family_gate" for g in gate_hits)
    )
    only_ch = not fids or all(_strip_checker_prefix(f) in checker_infra_ids for f in fids)
    return out_tok > 0 and d_lat > 0 and c_zero and gates_ok and only_ch


def checker_fault_from_trajectory(
    record: Mapping[str, Any],
    ce: Mapping[str, Any],
    fids: list[str],
    ok_run: bool,
    *,
    checker_infra_ids: frozenset[str],
) -> tuple[bool, list[str]]:
    """Detect checker-only faults on new and legacy RL trajectory rows."""
    if ok_run:
        return False, []
    explicit_cfids = [
        str(f).strip() for f in (record.get("checker_failure_ids") or ()) if str(f).strip()
    ]
    scoped_cfids = [_strip_checker_prefix(f) for f in fids if f.startswith("checker:")]
    role = str(record.get("fault_role") or record.get("fault_owner") or "").strip().lower()
    if (
        role == "checker"
        or bool(record.get("checker_infra"))
        or bool(explicit_cfids)
        or "checker_unavailable" in fids
        or bool(scoped_cfids)
    ):
        cfids = list(dict.fromkeys([*explicit_cfids, *scoped_cfids])) or ["checker_unavailable"]
        return True, cfids
    if _is_legacy_checker_only_trace(record, ce, fids, checker_infra_ids):
        return True, (list(dict.fromkeys(fids)) or ["checker_unavailable"])
    return False, []


def verdict_is_valid(report: Mapping[str, Any], checker: Mapping[str, Any]) -> bool:
    """Return True when the canary or checker AuditVerdict payload validates cleanly."""
    if report.get("deterministic_canary_graded"):
        return (
            bool(report["canary_verdict_valid"])
            if "canary_verdict_valid" in report
            else not validate_audit_verdict(report.get("normalized_audit_verdict"))
        )
    return checker.get("status") == "ok" and not validate_audit_verdict(checker.get("parsed_json"))


def checker_infra_active(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any],
    gates: Mapping[str, Any],
    *,
    part_failure_id_fn: Any,
) -> str | None:
    """Return the checker-fault reason when drafter succeeded and only checker failed."""
    if drafter.get("status") != "ok" or not gates_only_diversity_block(gates):
        return None
    if not checker:
        return "checker_unavailable" if gates and not bool(gates.get("passed", True)) else None
    fid = part_failure_id_fn(checker)
    if fid in CHECKER_INFRA_IDS:
        return str(fid)
    c_lat = checker.get("latency_ms")
    if checker.get("status") != "ok" and (
        not isinstance(c_lat, int | float) or isinstance(c_lat, bool) or c_lat <= 0
    ):
        return str(fid or "checker_unavailable")
    return None


def report_has_failure(
    report: Mapping[str, Any], target_fid: str, *, part_failure_id_fn: Any
) -> bool:
    """Return True when drafter, checker, or trajectory records ``target_fid``."""
    parts = (report.get("drafter"), report.get("mismatch_checker"))
    if any(part_failure_id_fn(p) == target_fid for p in parts):
        return True
    raw_traj = report.get("rl_trajectory_record")
    fids = raw_traj.get("failure_ids") if isinstance(raw_traj, Mapping) else None
    return isinstance(fids, list) and target_fid in fids


__all__ = [
    "checker_fault_from_trajectory",
    "checker_infra_active",
    "gates_only_diversity_block",
    "report_has_failure",
    "verdict_is_valid",
]
