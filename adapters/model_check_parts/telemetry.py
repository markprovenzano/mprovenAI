"""Redacted JSONL trajectory logging and catalog-weighted reward scoring for gate loops."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.budget import CycleBudgetTracker
from adapters.transport_parts.constants import HTTP_PAYMENT_REQUIRED, HTTP_TOO_MANY_REQUESTS
from mprovenAI.harness.runtime_policy import (
    RL_TRAJECTORY_SCHEMA_PATH,
    build_trajectory_record,
    redact_payload_values,
    verify_telemetry_redaction,
)
from mprovenAI.harness.validate import load_schema, validate_payload

from .reports import _ensure_safe_output_path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def resolve_trajectory_schema_path(schema_path: Path | str | None = None) -> Path:
    """Resolve the ``rl_trajectory_record.json`` schema path across local and external CWDs."""
    candidate = Path(schema_path) if schema_path is not None else RL_TRAJECTORY_SCHEMA_PATH
    if candidate.exists() or candidate.is_absolute():
        return candidate
    repo_candidate = _REPO_ROOT / candidate
    return repo_candidate if repo_candidate.exists() else candidate


def validate_and_redact_trajectory(
    record: Mapping[str, Any],
    *,
    schema_path: Path | str | None = None,
) -> dict[str, Any]:
    """Redact, schema-validate, and redaction-verify one ``rl_trajectory_record`` mapping."""
    if not isinstance(record, Mapping):
        raise ValueError("rl_trajectory_record requires a JSON object mapping")
    redacted = dict(redact_payload_values(record, redact_pii=True))
    schema = load_schema(resolve_trajectory_schema_path(schema_path))
    schema_errors = validate_payload(redacted, schema)
    if schema_errors:
        raise ValueError(f"invalid rl_trajectory_record emitted: {schema_errors}")
    redaction_hits = verify_telemetry_redaction(redacted, check_pii=True)
    if redaction_hits:
        raise ValueError(f"unredacted telemetry detected: {redaction_hits}")
    return redacted


def append_trajectory_jsonl(
    log_path: Path | str,
    record: Mapping[str, Any],
    *,
    schema_path: Path | str | None = None,
    catalogs_dir: Path | None = None,
) -> str:
    """Redact, validate fail-closed, and append one compact JSONL trajectory line."""
    redacted = validate_and_redact_trajectory(record, schema_path=schema_path)
    target = _ensure_safe_output_path(log_path, catalogs_dir=catalogs_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(redacted, sort_keys=True, separators=(",", ":")) + "\n"
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line)
    return str(target)


def _transport_failure_id(report: Mapping[str, Any] | None) -> str | None:
    """Normalize transport HTTP status or error metadata into a catalog failure_id."""
    if not isinstance(report, Mapping):
        return None
    error = report.get("error")
    if isinstance(error, Mapping):
        code = error.get("status_code")
        if code == HTTP_TOO_MANY_REQUESTS:
            return "rate_limit_exceeded"
        if code == HTTP_PAYMENT_REQUIRED:
            return "billing_required"
        raw_fid = error.get("failure_id")
        if isinstance(raw_fid, str) and raw_fid.strip():
            return raw_fid.strip()
        if code is not None:
            return "model_unavailable"
    return "model_unavailable" if report.get("status") == "error" else None


def _gates_only_diversity_violation(gate_summary: Mapping[str, Any]) -> bool:
    """Return True when gate hits consist strictly of distinct-family pairing blocks."""
    if bool(gate_summary.get("passed", True)):
        return True
    hits = gate_summary.get("hits")
    if not isinstance(hits, list) or not hits:
        fids = [str(f).strip() for f in (gate_summary.get("failure_ids") or ()) if str(f).strip()]
        return bool(fids) and all(f == "distinct_model_family_violation" for f in fids)
    return all(
        isinstance(h, Mapping)
        and str(h.get("gate_id") or "").strip() == "distinct_model_family_gate"
        for h in hits
    )


def is_checker_only_fault(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    gate_summary: Mapping[str, Any],
) -> bool:
    """Return True when drafter succeeded and only checker execution or pairing failed."""
    if drafter.get("status") != "ok" or not _gates_only_diversity_violation(gate_summary):
        return False
    return not isinstance(checker, Mapping) or checker.get("status") != "ok"


def collect_checker_failure_ids(
    checker: Mapping[str, Any] | None, gate_summary: Mapping[str, Any]
) -> list[str]:
    """Collect deduplicated checker transport or pairing failure identifiers."""
    fids: list[str] = []
    if fid := _transport_failure_id(checker):
        fids.append(fid)
    for item in gate_summary.get("failure_ids", []):
        if isinstance(item, str) and item.strip() == "distinct_model_family_violation":
            fids.append("distinct_model_family_violation")
    return list(dict.fromkeys(fids)) or ["checker_unavailable"]


def collect_loop_failure_ids(
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    gate_summary: Mapping[str, Any],
) -> list[str]:
    """Collect deduplicated transport and gate failure identifiers for RL trajectories."""
    if is_checker_only_fault(drafter, checker, gate_summary):
        cfids = collect_checker_failure_ids(checker, gate_summary)
        return list(
            dict.fromkeys(
                [
                    "checker_unavailable",
                    *(f"checker:{f}" for f in cfids if f != "checker_unavailable"),
                ]
            )
        )
    failure_ids: list[str] = []
    for report in (drafter, checker):
        if fid := _transport_failure_id(report):
            failure_ids.append(fid)
    failure_ids.extend(
        item.strip()
        for item in gate_summary.get("failure_ids", [])
        if isinstance(item, str) and item.strip()
    )
    return list(dict.fromkeys(failure_ids))


def compute_loop_reward(
    profile: Mapping[str, Any], agreement_status: str, metrics: Mapping[str, Any]
) -> float:
    """Compute a catalog-weighted scalar reward signal from agreement, cost, and latency."""
    rl_tuning = profile.get("rl_tuning")
    raw_w = rl_tuning.get("reward_weights") if isinstance(rl_tuning, Mapping) else None
    w: Mapping[str, Any] = raw_w if isinstance(raw_w, Mapping) else {}
    gate_pass = float(w.get("gate_pass_bonus", 1.0))
    if agreement_status == "agreed":
        base = gate_pass
    elif agreement_status == "disagreement_flagged":
        base = gate_pass + float(w.get("escalation_penalty", -0.5))
    else:
        base = float(w.get("block_penalty", -1.0))
    cost_term = float(w.get("cost_penalty_weight", -0.1)) * float(
        metrics.get("estimated_cost_usd", 0.0)
    )
    lat_s = min(float(metrics.get("total_latency_ms", 0)) / 1000.0, 60.0) / 60.0
    return round(base + cost_term + float(w.get("latency_penalty_weight", -0.02)) * lat_s, 6)


def build_gate_loop_trajectory(  # noqa: PLR0913
    *,
    profile: Mapping[str, Any],
    step_name: str,
    goal: Mapping[str, Any] | None,
    drafter: Mapping[str, Any],
    checker: Mapping[str, Any] | None,
    agreement_status: str,
    gate_summary: Mapping[str, Any],
    metrics: Mapping[str, Any],
    routing_summary: Mapping[str, Any],
    trajectory_schema_path: Path | str | None = None,
    budget_tracker: CycleBudgetTracker | None = None,
) -> dict[str, Any]:
    """Build, redact, and schema-validate one ``rl_trajectory_record`` payload."""
    traj_status = "blocked" if agreement_status == "blocked" else "reviewed"
    checker_only = is_checker_only_fault(drafter, checker, gate_summary)
    failure_ids = collect_loop_failure_ids(drafter, checker, gate_summary)
    reward_signal = 0.0 if checker_only else compute_loop_reward(profile, agreement_status, metrics)
    drafter_id = str(drafter.get("model_id", "")).strip() or None
    checker_id = (
        str(checker.get("model_id", "")).strip() or None if isinstance(checker, Mapping) else None
    )
    raw_tier = drafter.get("delegation_tier")
    clean_tier = raw_tier.strip() if isinstance(raw_tier, str) and raw_tier.strip() else None
    record = build_trajectory_record(
        profile=profile,
        step_name=step_name,
        phase_before="DRAFT_AND_CHECK",
        phase_after="REVIEWED" if traj_status == "reviewed" else None,
        status=traj_status,
        reward_signal=reward_signal,
        goal=goal,
        stages_executed=["draft", "mismatch_check", "deterministic_gates", "emit_telemetry"],
        failure_ids=failure_ids,
        latency_ms=int(metrics["total_latency_ms"]),
        router_id=routing_summary.get("router_id"),
        selected_model_id=drafter_id,
        selected_delegation_tier=clean_tier,
        estimated_cost_usd=float(metrics["estimated_cost_usd"]),
        input_tokens=int(metrics["input_tokens"]),
        output_tokens=int(metrics["output_tokens"]),
        attempt_count=max(1, len(metrics["attempted_models"])),
        attempted_models=metrics["attempted_models"],
        redact_pii=True,
    )
    gate_hit_ids = [
        str(item["gate_id"])
        for item in gate_summary.get("hits", [])
        if isinstance(item, Mapping) and str(item.get("gate_id", "")).strip()
    ]
    record["checker_evaluation"] = {
        "drafter_model_id": drafter_id,
        "checker_model_id": checker_id,
        "agreement_status": agreement_status,
        "gate_passed": bool(gate_summary.get("passed", False)),
        "gate_hit_count": int(gate_summary.get("hit_count", 0)),
        "gate_hits": gate_hit_ids,
        **{
            k: int(metrics[k])
            for k in ("drafter_latency_ms", "checker_latency_ms", "total_latency_ms")
        },
    }
    if budget_tracker is not None:
        record["budget_halt"] = budget_tracker.to_trajectory_budget_halt()
    return validate_and_redact_trajectory(record, schema_path=trajectory_schema_path)


__all__ = [
    "append_trajectory_jsonl",
    "build_gate_loop_trajectory",
    "collect_checker_failure_ids",
    "collect_loop_failure_ids",
    "compute_loop_reward",
    "is_checker_only_fault",
    "resolve_trajectory_schema_path",
    "validate_and_redact_trajectory",
]
