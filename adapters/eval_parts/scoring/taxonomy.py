"""Root-cause failure taxonomy aggregation across eval runs."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.eval_parts.faults.failure_reasons import classify_concrete_failure_reason
from adapters.eval_parts.faults.infra_faults import is_infra_fault_metric
from adapters.eval_parts.scoring.metrics import VARIANT_STEP_PREFIX, trajectory_to_run_record
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_sensitive_text

_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", re.IGNORECASE)

_DURATION_SECONDS: dict[str, float] = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
}


def observed_usage_block(
    ts: str, totals: list[int], models: list[dict[str, Any]]
) -> dict[str, Any]:
    """Assemble the normalized ``observed_usage`` block for routing-feedback snapshots."""
    return {
        "snapshot_at_utc": ts,
        "scope": "workspace",
        "total_requests": totals[0],
        "total_input_tokens": totals[1],
        "total_output_tokens": totals[2],
        "models": models,
    }


def parse_since_cutoff(since: str | None, *, now_utc: datetime | None = None) -> datetime | None:
    """Parse relative duration (``24h``, ``7d``, ``30m``) or ISO-8601 UTC cutoff timestamp."""
    if since is None or not str(since).strip():
        return None
    raw = str(since).strip()
    if match := _DURATION_RE.fullmatch(raw):
        amount = float(match.group(1))
        unit = match.group(2).lower()
        ref = now_utc.astimezone(UTC) if now_utc is not None else datetime.now(UTC)
        return ref - timedelta(seconds=amount * _DURATION_SECONDS[unit])
    iso = f"{raw[:-1]}+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(
            f"invalid --since value {since!r}; provide duration like '24h', '7d', '30m' "
            "or an ISO-8601 UTC timestamp"
        ) from exc
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def load_active_canonical_slot_ids(catalogs_dir: Path | None = None) -> frozenset[str]:
    """Load non-paused canonical ``model_id`` identifiers from ``catalogs/models.json``."""
    root = catalogs_dir or Path("catalogs")
    payload, err = load_catalog_payload(root / "models.json")
    if err is not None or not isinstance(payload, Mapping):
        return frozenset()
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return frozenset()
    return frozenset(
        str(entry["model_id"]).strip()
        for entry in raw_models
        if isinstance(entry, Mapping)
        and str(entry.get("model_id") or "").strip()
        and str(entry.get("status") or "").strip().lower() != "paused"
    )


def run_timestamp_pair(run: Mapping[str, Any]) -> tuple[float, str] | None:
    """Extract ``(epoch_seconds, iso_text)`` from one run record when a timestamp is present."""
    for key in ("timestamp_utc", "recorded_at_utc", "evaluated_at_utc", "last_evaluated_at"):
        raw = run.get(key)
        if isinstance(raw, str) and raw.strip():
            text = raw.strip()
            iso = f"{text[:-1]}+00:00" if text.endswith("Z") else text
            try:
                parsed = datetime.fromisoformat(iso)
            except ValueError:
                continue
            dt = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
            return dt.timestamp(), text
        if isinstance(raw, int | float) and not isinstance(raw, bool) and float(raw) > 0:
            epoch = float(raw)
            return epoch, datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None


def _run_epoch_seconds(run: Mapping[str, Any]) -> float | None:
    pair = run_timestamp_pair(run)
    return pair[0] if pair is not None else None


def _run_base_slot_id(run: Mapping[str, Any]) -> str:
    base = str(run.get("base_slot_id") or "").strip()
    if base:
        return base.split("[", 1)[0]
    slot = str(run.get("slot_id") or "").strip()
    return slot.split("[", 1)[0]


def filter_trajectory_runs(
    runs: Sequence[dict[str, Any]],
    *,
    since: str | None = None,
    active_only: bool = False,
    catalogs_dir: Path | None = None,
    now_utc: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Filter normalized digest runs by ``--since`` recency and ``--active-only`` slots."""
    cutoff = parse_since_cutoff(since, now_utc=now_utc)
    cutoff_epoch = cutoff.timestamp() if cutoff is not None else None
    active_slots = load_active_canonical_slot_ids(catalogs_dir) if active_only else None
    kept: list[dict[str, Any]] = []
    excluded_since = excluded_inactive = 0
    for run in runs:
        if cutoff_epoch is not None:
            epoch = _run_epoch_seconds(run)
            if epoch is None or epoch < cutoff_epoch:
                excluded_since += 1
                continue
        if active_slots is not None and _run_base_slot_id(run) not in active_slots:
            excluded_inactive += 1
            continue
        kept.append(run)
    meta: dict[str, Any] = {
        "since": str(since).strip() if since and str(since).strip() else None,
        "since_utc": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ") if cutoff is not None else None,
        "active_only": bool(active_only),
        "excluded_since_runs": excluded_since,
        "excluded_inactive_runs": excluded_inactive,
    }
    return kept, meta


def parse_trajectory_jsonl_runs(
    target: Path, *, include_variants: bool = False
) -> tuple[list[dict[str, Any]], int, int]:
    """Read trajectory JSONL lines into normalized run records and malformed/variant counts."""
    runs: list[dict[str, Any]] = []
    malformed = excluded_variants = 0
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        if not (clean := raw_line.strip()):
            continue
        try:
            parsed = json.loads(clean)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(parsed, Mapping):
            malformed += 1
            continue
        if (
            str(parsed.get("step_name") or "").startswith(VARIANT_STEP_PREFIX)
            and not include_variants
        ):
            excluded_variants += 1
            continue
        runs.append(trajectory_to_run_record(parsed))
    return runs, malformed, excluded_variants


def _num_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _num_int(value: Any) -> int:
    return (
        max(0, int(value)) if isinstance(value, int | float) and not isinstance(value, bool) else 0
    )


def _is_verified_success(run: Mapping[str, Any]) -> bool:
    if run.get("benchmark_passed") is False or run.get("screen_passed") is False:
        return False
    if "benchmark_passed" in run:
        return bool(run.get("benchmark_passed"))
    if "screen_passed" in run:
        return bool(run.get("screen_passed")) and str(run.get("status") or "").strip() == "ok"
    return (
        str(run.get("status") or "").strip() == "ok"
        and str(run.get("agreement_status") or "").strip() == "agreed"
    )


def _resolved_taxonomy_reason(run: Mapping[str, Any], *, fallback: str) -> str:
    raw_reason = str(run.get("failure_reason") or "").strip()
    raw_err = run.get("error")
    err: Mapping[str, Any] = raw_err if isinstance(raw_err, Mapping) else {}
    code = run.get("last_http_status") or run.get("status_code") or err.get("status_code")
    detail = str(
        run.get("last_error_reason") or err.get("detail") or err.get("message") or ""
    ).strip()
    fc = str(run.get("fault_class") or err.get("fault_class") or "").strip()
    vague = {
        "",
        "model_unavailable",
        "endpoint_unreachable",
        "provider_timeout",
        "billing_required",
    }
    if raw_reason in vague:
        refined = classify_concrete_failure_reason(
            status_code=code if isinstance(code, int) and not isinstance(code, bool) else None,
            failure_id=raw_reason or None,
            detail=detail,
            fault_class=fc,
        )
        if refined:
            return redact_sensitive_text(refined, redact_pii=True)
    return redact_sensitive_text(raw_reason or fallback, redact_pii=True)


def build_failure_taxonomy(runs: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Count drafter-attributed concrete failure reasons and failed benchmark checks."""
    counts: Counter[str] = Counter()
    for run in runs:
        if run.get("fault_owner") == "checker" or run.get("checker_infra"):
            continue
        if _is_verified_success(run):
            continue
        if is_infra_fault_metric(run):
            counts[_resolved_taxonomy_reason(run, fallback="infra_fault")] += 1
            continue
        failed_checks = run.get("failed_checks")
        if isinstance(failed_checks, list) and failed_checks:
            for check_id in failed_checks:
                label = redact_sensitive_text(str(check_id).strip(), redact_pii=True)
                if label:
                    counts[f"rubric:{label}"] += 1
            continue
        rubric_fail = run.get("benchmark_passed") is False or run.get("screen_passed") is False
        fallback = "rubric_failed" if rubric_fail else "unclassified_failure"
        counts[_resolved_taxonomy_reason(run, fallback=fallback)] += 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


def _slot_cost_and_thinking(
    slot_runs: Sequence[Mapping[str, Any]],
) -> tuple[float | None, float]:
    total_cost = sum(_num_float(item.get("estimated_cost_usd")) for item in slot_runs)
    successes = sum(int(_is_verified_success(item)) for item in slot_runs)
    think_vals = [_num_int(item.get("thinking_tokens")) for item in slot_runs]
    cpvs = round(total_cost / successes, 6) if successes > 0 else None
    avg_think = round(sum(think_vals) / len(think_vals), 1) if think_vals else 0.0
    return cpvs, avg_think


def attach_taxonomy_and_cost(
    summary: dict[str, Any], runs: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Attach failure taxonomy, per-slot cost per verified success, and thinking-token averages."""
    by_slot = summary.get("by_slot")
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for run in runs:
        if slot_id := str(run.get("slot_id") or "").strip():
            grouped[slot_id].append(run)
    if isinstance(by_slot, dict):
        for slot_id, stats in by_slot.items():
            if isinstance(stats, dict):
                cpvs, avg_think = _slot_cost_and_thinking(grouped.get(str(slot_id), []))
                stats["cost_per_verified_success_usd"] = cpvs
                stats["avg_thinking_tokens"] = avg_think
    summary["failure_taxonomy"] = build_failure_taxonomy(runs)
    return summary


__all__ = [
    "attach_taxonomy_and_cost",
    "build_failure_taxonomy",
    "filter_trajectory_runs",
    "load_active_canonical_slot_ids",
    "observed_usage_block",
    "parse_since_cutoff",
    "parse_trajectory_jsonl_runs",
    "run_timestamp_pair",
]
