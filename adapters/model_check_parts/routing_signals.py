"""Quota cooldown and fresh Pareto signals for dynamic slot ranking."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.quota import resolve_quota_state_path
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.policy import DEFAULT_RESILIENCE_CATALOG_PATH
from adapters.quota_parts.slot_faults import slot_fault_key
from adapters.quota_parts.state import load_quota_state

from .vram_routing import effective_expected_latency_ms, order_candidates_with_vram  # noqa: F401

RELIABLE_PASS_RATE_FLOOR = 0.85
ROUTING_FEEDBACK_ENV = "MPROVEN_ROUTING_FEEDBACK_PATH"
_DEFAULT_FEEDBACK_MAX_AGE_SECONDS = 259_200.0
_QUARANTINED_HEALTH_TIER = 3
_DOMAIN_FIELDS = ("task_domain", "domain", "suite_id")


def _num_int(val: Any) -> int:
    return max(0, int(val)) if isinstance(val, int | float) and not isinstance(val, bool) else 0


def _num_float(val: Any, default: float) -> float:
    return float(val) if isinstance(val, int | float) and not isinstance(val, bool) else default


def feedback_max_age_seconds(catalog_path: Path | None = None) -> float:
    """Read the catalog freshness window, using a three-day default when it is absent."""
    path = catalog_path or DEFAULT_RESILIENCE_CATALOG_PATH
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _DEFAULT_FEEDBACK_MAX_AGE_SECONDS
    policies = payload.get("resilience") if isinstance(payload, Mapping) else None
    if not isinstance(policies, list):
        return _DEFAULT_FEEDBACK_MAX_AGE_SECONDS
    for policy in policies:
        age = _governor_age(policy)
        if age is not None:
            return age
    return _DEFAULT_FEEDBACK_MAX_AGE_SECONDS


def _governor_age(policy: Any) -> float | None:
    if not isinstance(policy, Mapping):
        return None
    governor = policy.get("aimd_governor")
    if not isinstance(governor, Mapping):
        return None
    raw = governor.get("routing_feedback_max_age_seconds")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return None
    return float(raw)


def _parse_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def feedback_is_fresh(feedback: Mapping[str, Any] | None, now: float, max_age: float) -> bool:
    """Return True for undated snapshots and for snapshots inside ``max_age`` seconds."""
    if not isinstance(feedback, Mapping):
        return False
    raw = feedback.get("snapshot_at_utc")
    if not isinstance(raw, str) or not raw.strip():
        return True
    parsed = _parse_utc(raw)
    if parsed is None:
        return True
    return now - parsed.timestamp() <= max_age


def load_live_quota_state(path: Path | None = None) -> dict[str, Any]:
    """Load quota state from ``path`` or the isolated resolver path."""
    return load_quota_state(path if path is not None else resolve_quota_state_path())


def quota_document(
    quota_state: Mapping[str, Any] | None, quota_state_path: Path | None
) -> dict[str, Any]:
    """Return an explicit quota document or the live ledger document."""
    if isinstance(quota_state, Mapping):
        return dict(quota_state)
    return load_live_quota_state(quota_state_path)


def feedback_document(
    feedback: Mapping[str, Any] | None,
    routing_feedback_path: Path | str | None,
    loader: Any,
) -> Mapping[str, Any] | None:
    """Return explicit feedback, or the document loaded from ``routing_feedback_path``."""
    if isinstance(feedback, Mapping):
        return feedback
    if routing_feedback_path is None:
        return None
    loaded = loader(routing_feedback_path)
    return loaded if isinstance(loaded, Mapping) else None


def isolated_default_feedback_path(default_path: Path) -> Path | None:
    """Return the live feedback path, keeping unit tests off the ledger file."""
    override = os.environ.get(ROUTING_FEEDBACK_ENV, "").strip()
    if override:
        return Path(override)
    if "unittest" in sys.modules:
        return None
    return default_path


def task_domain_from_goal(goal: Mapping[str, Any] | None) -> str | None:
    """Read a task domain from the first populated catalog goal field."""
    if not isinstance(goal, Mapping):
        return None
    for key in _DOMAIN_FIELDS:
        raw = goal.get(key)
        if isinstance(raw, str) and raw.strip() and raw.strip().lower() != "all":
            return raw.strip()
    return None


def _until(raw: Mapping[str, Any]) -> float:
    cool = raw.get("cooldown_until", 0)
    reset = raw.get("header_reset_until", 0)
    cool_f = float(cool) if isinstance(cool, int | float) and not isinstance(cool, bool) else 0.0
    reset_f = (
        float(reset) if isinstance(reset, int | float) and not isinstance(reset, bool) else 0.0
    )
    return max(cool_f, reset_f)


def _bucket_key(model: Mapping[str, Any]) -> str:
    endpoint = model.get("endpoint_url")
    secret = model.get("secret_ref")
    explicit = model.get("quota_bucket_key")
    return derive_bucket_key(
        provider=str(model.get("provider") or ""),
        endpoint_url=endpoint if isinstance(endpoint, str) else None,
        secret_ref=secret if isinstance(secret, str) else None,
        quota_bucket_key=explicit if isinstance(explicit, str) else None,
    )


def _pool_key(model: Mapping[str, Any]) -> str:
    endpoint = model.get("endpoint_url")
    secret = model.get("secret_ref")
    explicit = model.get("quota_pool_key")
    return derive_pool_key(
        provider=str(model.get("provider") or ""),
        endpoint_url=endpoint if isinstance(endpoint, str) else None,
        secret_ref=secret if isinstance(secret, str) else None,
        quota_pool_key=explicit if isinstance(explicit, str) else None,
    )


def cooled_slot_ids(
    state: Mapping[str, Any] | None,
    models: Sequence[Mapping[str, Any]] | None,
    now: float,
) -> set[str]:
    """Return slot ids whose bucket, shared provider pool, or per-slot cooldown is open."""
    if not isinstance(state, Mapping):
        return set()
    raw_buckets = state.get("buckets")
    buckets = raw_buckets if isinstance(raw_buckets, Mapping) else {}
    raw_pools = state.get("pools")
    pools = raw_pools if isinstance(raw_pools, Mapping) else {}
    raw_faults = state.get("slot_cooldowns")
    faults = raw_faults if isinstance(raw_faults, Mapping) else {}
    cooled: set[str] = set()
    rows = models if isinstance(models, Sequence) and not isinstance(models, str | bytes) else ()
    for model in rows:
        if not isinstance(model, Mapping):
            continue
        slot_id = str(model.get("model_id") or "").strip()
        if not slot_id:
            continue
        bucket = _bucket_key(model)
        pool = _pool_key(model)
        bucket_row = buckets.get(bucket)
        pool_row = pools.get(pool)
        fault_row = faults.get(slot_fault_key(bucket, slot_id))
        bucket_hot = isinstance(bucket_row, Mapping) and _until(bucket_row) > now
        pool_hot = isinstance(pool_row, Mapping) and _until(pool_row) > now
        slot_hot = isinstance(fault_row, Mapping) and _until(fault_row) > now
        if bucket_hot or pool_hot or slot_hot:
            cooled.add(slot_id)
    return cooled


def _merge_usage(merged: dict[str, dict[str, Any]], raw_models: Any) -> None:
    if not isinstance(raw_models, Sequence) or isinstance(raw_models, str | bytes):
        return
    for entry in raw_models:
        mid = str(entry.get("model_id") or "").strip() if isinstance(entry, Mapping) else ""
        if mid:
            cur = merged.setdefault(mid, {})
            cur.update({k: v for k, v in entry.items() if k not in cur or k == "requests"})


def index_feedback_slots(feedback: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Merge slot outcomes with observed usage rows."""
    if not isinstance(feedback, Mapping):
        return {}
    merged: dict[str, dict[str, Any]] = {
        str(k).strip(): dict(v)
        for k, v in (feedback.get("slot_outcomes") or {}).items()
        if isinstance(v, Mapping) and str(k).strip()
    }
    usage = feedback.get("observed_usage")
    _merge_usage(merged, usage.get("models") if isinstance(usage, Mapping) else None)
    return merged


def _health_tier(stats: Mapping[str, Any]) -> int:
    """Map slot health into rank tier: 0=healthy, 1=degraded, 2=billing_required, 3=quarantined."""
    health = str(stats.get("health_status") or "healthy").strip().lower()
    reason = str(stats.get("failure_reason") or "").strip().lower()
    if health == "quarantined" or bool(stats.get("quarantined")):
        return _QUARANTINED_HEALTH_TIER
    billing = (
        "billing_required" in {health, reason}
        or bool(stats.get("billing_required"))
        or _num_int(stats.get("billing_required_hits")) > 0
    )
    if billing:
        return 2
    degraded = (
        health in {"rate_limited", "degraded", "unavailable"}
        or bool(stats.get("rate_limited"))
        or _num_int(stats.get("rate_limit_hits")) > 0
    )
    return 1 if degraded else 0


def quarantined_slot_ids(feedback: Mapping[str, Any] | None) -> set[str]:
    """Return slot IDs quarantined with zero weight in ``feedback``."""
    if not isinstance(feedback, Mapping):
        return set()
    found = {
        str(s).strip()
        for s in (feedback.get("quarantined_slots") or ())
        if isinstance(s, str) and s.strip()
    }
    for sid, stats in index_feedback_slots(feedback).items():
        if _health_tier(stats) >= _QUARANTINED_HEALTH_TIER:
            found.add(sid)
    return found


def _frontier(feedback: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(feedback, Mapping):
        return set()
    raw = feedback.get("pareto_frontier")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return set()
    return {str(item).strip() for item in raw if str(item).strip()}


def _domain_rate(feedback: Mapping[str, Any] | None, slot_id: str, domain: str | None) -> float:
    if not domain or not isinstance(feedback, Mapping):
        return 0.0
    scores = feedback.get("domain_scores")
    slot = scores.get(slot_id) if isinstance(scores, Mapping) else None
    row = slot.get(domain) if isinstance(slot, Mapping) else None
    if not isinstance(row, Mapping):
        return 0.0
    return _num_float(row.get("pass_rate"), 0.0)


def _rank_key(
    pair: tuple[int, str],
    ctx: tuple[
        Mapping[str, Mapping[str, Any]], set[str], set[str], Mapping[str, Any] | None, str | None
    ],
) -> tuple[int, int, int, float, int, int, float, int]:
    idx, slot_id = pair
    slot_map, frontier, cooled, feedback, domain = ctx
    stats = slot_map.get(slot_id)
    if isinstance(stats, Mapping):
        tier = _health_tier(stats)
        reqs = _num_int(stats.get("requests", stats.get("sample_count", 0)))
        rate = _num_float(stats.get("pass_rate"), 1.0 if reqs == 0 else 0.0)
    else:
        tier, reqs, rate = 0, 0, 1.0
    reliable = 0 if rate >= RELIABLE_PASS_RATE_FLOOR else 1
    return (
        int(slot_id in cooled),
        tier,
        int(slot_id not in frontier),
        -_domain_rate(feedback, slot_id, domain),
        reliable,
        reqs,
        -rate,
        idx,
    )


def order_candidates(  # noqa: PLR0913
    candidate_ids: Sequence[str],
    feedback: Mapping[str, Any] | None,
    cooled: set[str],
    task_domain: str | None,
    *,
    models: Sequence[Mapping[str, Any]] | None = None,
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
) -> list[str]:
    """Rank candidates, dropping cooled/quarantined slots and factoring live VRAM latency."""
    slot_map = index_feedback_slots(feedback)
    quarantined = quarantined_slot_ids(feedback)
    frontier = _frontier(feedback)
    blocked = cooled | quarantined
    if loaded_local_models is not None:
        return order_candidates_with_vram(
            candidate_ids,
            slot_map=slot_map,
            blocked=blocked,
            feedback=feedback,
            task_domain=task_domain,
            models=models,
            loaded_local_models=loaded_local_models,
            expected_batch_size=expected_batch_size,
            health_tier_fn=_health_tier,
            domain_rate_fn=_domain_rate,
        )
    ctx = (slot_map, frontier, blocked, feedback, task_domain)
    ordered = [sid for _, sid in sorted(enumerate(candidate_ids), key=lambda p: _rank_key(p, ctx))]
    opened = [slot_id for slot_id in ordered if slot_id not in blocked]
    return opened or ordered
