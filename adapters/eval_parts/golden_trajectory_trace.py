"""Trace normalization helpers converting dogfood, harness, and synthetic runs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_STATE_MAP: dict[str, str] = {
    "advanced": "ADVANCED",
    "committed": "ADVANCED",
    "reviewed": "ADVANCED",
    "ready_for_approval": "ADVANCED",
    "ok": "ADVANCED",
    "completed": "ADVANCED",
    "passed": "ADVANCED",
    "halted": "HALTED",
    "exhausted": "HALTED",
    "budget_halted": "HALTED",
    "blocked": "BLOCKED",
    "disagreement_flagged": "BLOCKED",
    "unverified_claims": "BLOCKED",
    "error": "BLOCKED",
    "failed": "BLOCKED",
    "held": "BLOCKED",
}


def norm_path(raw: Any) -> str:
    """Normalize a workspace path string to clean POSIX form."""
    return str(raw or "").strip().replace("\\", "/").lstrip("./")


def clean_str_list(raw: Any, *, normalize_paths: bool = False) -> list[str]:
    """Extract a list of trimmed non-blank strings from ``raw``."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    out: list[str] = []
    for item in raw:
        val = norm_path(item) if normalize_paths else str(item or "").strip()
        if val:
            out.append(val)
    return out


def as_map(value: Any) -> Mapping[str, Any]:
    """Return ``value`` if it is a mapping, else an empty dict."""
    return value if isinstance(value, Mapping) else {}


def _nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return max(0, int(value))


def _nonneg_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return max(0.0, float(value))


def _extract_tool_calls(raw: Mapping[str, Any]) -> list[str]:
    direct = raw.get("tool_calls")
    if isinstance(direct, Sequence) and not isinstance(direct, str | bytes):
        out: list[str] = []
        for item in direct:
            if isinstance(item, Mapping):
                name = str(
                    item.get("tool_id") or item.get("name") or item.get("tool") or ""
                ).strip()
            else:
                name = str(item or "").strip()
            if name:
                out.append(name)
        return out
    receipts = raw.get("tool_receipts") or as_map(raw.get("verification")).get("tool_receipts")
    if isinstance(receipts, Sequence) and not isinstance(receipts, str | bytes):
        return [
            name
            for entry in receipts
            if isinstance(entry, Mapping)
            and (name := str(entry.get("tool_id") or entry.get("tool") or "").strip())
        ]
    return []


def _count_diff_lines(diff_text: str) -> int:
    count = 0
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")):
            count += 1
    return count


def _extract_diff_info(raw: Mapping[str, Any]) -> tuple[list[str], int]:
    diff_map = as_map(raw.get("final_diff"))
    touched = clean_str_list(
        diff_map.get("touched_files") or raw.get("changed_files") or raw.get("touched_files"),
        normalize_paths=True,
    )
    diff_text = str(
        diff_map.get("unified_diff") or raw.get("diff_preview") or raw.get("unified_diff") or ""
    )
    if diff_map.get("changed_lines") is not None:
        changed_lines = _nonneg_int(diff_map.get("changed_lines"))
    elif raw.get("changed_lines") is not None:
        changed_lines = _nonneg_int(raw.get("changed_lines"))
    else:
        changed_lines = _count_diff_lines(diff_text)
    return touched, changed_lines


def _extract_state_transitions(raw: Mapping[str, Any], final_state: str) -> list[str]:
    for key in ("state_transitions", "stages_executed"):
        found = clean_str_list(raw.get(key))
        if found:
            return found
    attempts = raw.get("attempts")
    if isinstance(attempts, Sequence) and not isinstance(attempts, str | bytes):
        steps = [
            str(a.get("verification_status") or "").strip()
            for a in attempts
            if isinstance(a, Mapping) and str(a.get("verification_status") or "").strip()
        ]
        if steps:
            return [*steps, final_state]
    before = str(raw.get("phase_before") or "").strip()
    after = str(raw.get("phase_after") or "").strip()
    if before or after:
        return [p for p in (before, after, final_state) if p]
    return [final_state]


def _normalize_final_state(raw: Mapping[str, Any]) -> str:
    candidate = str(raw.get("final_state") or raw.get("status") or "").strip()
    if not candidate and raw.get("halted"):
        return "HALTED"
    mapped = _STATE_MAP.get(candidate.lower())
    return mapped or (candidate.upper() if candidate else "BLOCKED")


def _extract_budget(raw_trace: Mapping[str, Any]) -> tuple[int, float, int]:
    budget = (
        as_map(raw_trace.get("budget"))
        or as_map(raw_trace.get("budget_guardrails"))
        or as_map(raw_trace.get("metrics"))
    )
    tok = _nonneg_int(
        budget.get("total_tokens")
        if budget.get("total_tokens") is not None
        else (
            budget.get("total_tokens_used")
            if budget.get("total_tokens_used") is not None
            else raw_trace.get("total_tokens")
        )
    )
    if tok == 0 and (raw_trace.get("input_tokens") or raw_trace.get("output_tokens")):
        tok = _nonneg_int(raw_trace.get("input_tokens")) + _nonneg_int(
            raw_trace.get("output_tokens")
        )
    cost = _nonneg_float(
        budget.get("cost_usd")
        if budget.get("cost_usd") is not None
        else (
            budget.get("estimated_cost_usd")
            if budget.get("estimated_cost_usd") is not None
            else raw_trace.get("estimated_cost_usd")
        )
    )
    wall = _nonneg_int(
        budget.get("wall_clock_ms")
        if budget.get("wall_clock_ms") is not None
        else (
            budget.get("elapsed_ms")
            if budget.get("elapsed_ms") is not None
            else (raw_trace.get("wall_clock_ms") or raw_trace.get("latency_ms"))
        )
    )
    return tok, cost, wall


def normalize_run_trace(raw_trace: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a synthetic, recorded, dogfood, or harness trace into canonical form."""
    final_state = _normalize_final_state(raw_trace)
    rc = as_map(raw_trace.get("retrieved_context"))
    paths = clean_str_list(
        rc.get("paths")
        or raw_trace.get("retrieved_paths")
        or raw_trace.get("included_files")
        or raw_trace.get("target_files"),
        normalize_paths=True,
    )
    proj_tokens = _nonneg_int(
        rc.get("projection_tokens")
        if rc.get("projection_tokens") is not None
        else (
            raw_trace.get("projection_tokens")
            if raw_trace.get("projection_tokens") is not None
            else raw_trace.get("input_tokens")
        )
    )
    touched, changed_lines = _extract_diff_info(raw_trace)
    total_tokens, cost_usd, wall_ms = _extract_budget(raw_trace)
    return {
        "tool_calls": _extract_tool_calls(raw_trace),
        "retrieved_paths": paths,
        "projection_tokens": proj_tokens,
        "state_transitions": _extract_state_transitions(raw_trace, final_state),
        "touched_files": touched,
        "changed_lines": changed_lines,
        "total_tokens": total_tokens,
        "cost_usd": cost_usd,
        "wall_clock_ms": wall_ms,
        "final_state": final_state,
        "telemetry_payload": dict(raw_trace),
    }


def _index_trace_sequence(items: Sequence[Any]) -> dict[str, Mapping[str, Any]]:
    indexed: dict[str, Mapping[str, Any]] = {}
    for idx, item in enumerate(items):
        if isinstance(item, Mapping):
            tid = str(item.get("trajectory_id") or item.get("step_name") or f"trace_{idx}").strip()
            if tid:
                indexed[tid] = item
    return indexed


def _parse_mapping_traces(parsed: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    nested = parsed.get("traces")
    if isinstance(nested, Mapping):
        return {
            str(k).strip(): v
            for k, v in nested.items()
            if str(k).strip() and isinstance(v, Mapping)
        }
    if isinstance(nested, list):
        return _index_trace_sequence(nested)
    if tid := str(parsed.get("trajectory_id") or "").strip():
        return {tid: parsed}
    return {
        str(k).strip(): v for k, v in parsed.items() if str(k).strip() and isinstance(v, Mapping)
    }


def load_recorded_traces(path: Path | str) -> dict[str, Mapping[str, Any]]:
    """Load recorded or live trajectory traces from a ``.json`` or ``.jsonl`` file."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(f"trajectory trace input path not found: {target}")
    raw_text = target.read_text(encoding="utf-8").strip()
    if not raw_text:
        return {}
    if target.suffix.lower() == ".jsonl":
        recs = [
            p
            for ln in raw_text.splitlines()
            if ln.strip() and isinstance(p := json.loads(ln), Mapping)
        ]
        return _index_trace_sequence(recs)
    parsed = json.loads(raw_text)
    if isinstance(parsed, Mapping):
        return _parse_mapping_traces(parsed)
    if isinstance(parsed, list):
        return _index_trace_sequence(parsed)
    raise ValueError(f"expected JSON object or list in trajectory trace file: {target}")
