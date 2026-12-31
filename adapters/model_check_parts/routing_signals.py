"""Quota cooldown and fresh Pareto signals for dynamic slot ranking."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.local_roster_hygiene import load_local_roster_hygiene_policy
from adapters.quota_parts.buckets import derive_bucket_key, resolve_governor_pool_key
from adapters.quota_parts.policy import DEFAULT_RESILIENCE_CATALOG_PATH
from adapters.quota_parts.slot_faults import slot_fault_key
from adapters.quota_parts.state import empty_quota_state, load_quota_state

from .vram_routing import (
    domain_rate_with_aliases,
    legacy_ids_for_model,
    order_candidates_with_vram,
    resolve_routing_slot_aliases,
)

RELIABLE_PASS_RATE_FLOOR = load_local_roster_hygiene_policy().high_pass_keep_floor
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
    """Load explicit test quota-state files; retired live quota_state.json stays empty."""
    return load_quota_state(path) if path is not None else empty_quota_state()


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
    cool, reset = raw.get("cooldown_until", 0), raw.get("header_reset_until", 0)
    return max(_num_float(cool, 0.0), _num_float(reset, 0.0))


def _bucket_key(model: Mapping[str, Any]) -> str:
    ep, sec, exp = model.get("endpoint_url"), model.get("secret_ref"), model.get("quota_bucket_key")
    return derive_bucket_key(
        provider=str(model.get("provider") or ""),
        endpoint_url=ep if isinstance(ep, str) else None,
        secret_ref=sec if isinstance(sec, str) else None,
        quota_bucket_key=exp if isinstance(exp, str) else None,
    )


def _pool_key(model: Mapping[str, Any]) -> str | None:
    ep, sec, exp = model.get("endpoint_url"), model.get("secret_ref"), model.get("quota_pool_key")
    return resolve_governor_pool_key(
        provider=str(model.get("provider") or ""),
        endpoint_url=ep if isinstance(ep, str) else None,
        secret_ref=sec if isinstance(sec, str) else None,
        quota_pool_key=exp if isinstance(exp, str) else None,
    )


def _row_hot(table: Any, key: str | None, now: float) -> bool:
    row = table.get(key) if isinstance(table, Mapping) and key else None
    return isinstance(row, Mapping) and _until(row) > now


def cooled_slot_ids(
    state: Mapping[str, Any] | None, models: Sequence[Mapping[str, Any]] | None, now: float
) -> set[str]:
    """Return slot ids whose bucket, shared provider pool, or per-slot cooldown is open."""
    if not isinstance(state, Mapping):
        return set()
    buckets, pools, faults = state.get("buckets"), state.get("pools"), state.get("slot_cooldowns")
    cooled: set[str] = set()
    rows = models if isinstance(models, Sequence) and not isinstance(models, str | bytes) else ()
    for model in rows:
        slot_id = str(model.get("model_id") or "").strip() if isinstance(model, Mapping) else ""
        if not slot_id:
            continue
        bucket = _bucket_key(model)
        legacy_hot = any(
            _row_hot(faults, slot_fault_key(bucket, lid), now)
            or (slot_id in bucket and _row_hot(buckets, bucket.replace(slot_id, lid), now))
            for lid in legacy_ids_for_model(model)
        )
        if (
            _row_hot(buckets, bucket, now)
            or _row_hot(pools, _pool_key(model), now)
            or _row_hot(faults, slot_fault_key(bucket, slot_id), now)
            or legacy_hot
        ):
            cooled.add(slot_id)
    return cooled


def _merge_usage(
    merged: dict[str, dict[str, Any]], raw_models: Any, aliases: Mapping[str, str]
) -> None:
    if not isinstance(raw_models, Sequence) or isinstance(raw_models, str | bytes):
        return
    for entry in raw_models:
        raw_mid = str(entry.get("model_id") or "").strip() if isinstance(entry, Mapping) else ""
        if mid := aliases.get(raw_mid, raw_mid):
            cur = merged.setdefault(mid, {})
            cur.update({k: v for k, v in entry.items() if k not in cur or k == "requests"})


def index_feedback_slots(
    feedback: Mapping[str, Any] | None,
    *,
    models: Sequence[Mapping[str, Any]] | None = None,
    alias_map: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Merge slot outcomes with observed usage rows, resolving legacy slot aliases."""
    if not isinstance(feedback, Mapping):
        return {}
    aliases = resolve_routing_slot_aliases(models, alias_map)
    merged: dict[str, dict[str, Any]] = {}
    for k, v in (feedback.get("slot_outcomes") or {}).items():
        if isinstance(v, Mapping) and (raw_sid := str(k).strip()):
            sid = aliases.get(raw_sid, raw_sid)
            if sid not in merged or raw_sid == sid:
                merged[sid] = dict(v)
    usage = feedback.get("observed_usage")
    _merge_usage(merged, usage.get("models") if isinstance(usage, Mapping) else None, aliases)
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


def quarantined_slot_ids(
    feedback: Mapping[str, Any] | None,
    *,
    models: Sequence[Mapping[str, Any]] | None = None,
    alias_map: Mapping[str, str] | None = None,
) -> set[str]:
    """Return canonical slot IDs quarantined with zero weight in ``feedback``."""
    if not isinstance(feedback, Mapping):
        return set()
    aliases = resolve_routing_slot_aliases(models, alias_map)
    found = {
        aliases.get(s.strip(), s.strip())
        for s in (feedback.get("quarantined_slots") or ())
        if isinstance(s, str) and s.strip()
    }
    for sid, stats in index_feedback_slots(feedback, models=models, alias_map=aliases).items():
        if _health_tier(stats) >= _QUARANTINED_HEALTH_TIER:
            found.add(sid)
    return found


def _frontier(feedback: Mapping[str, Any] | None, aliases: Mapping[str, str]) -> set[str]:
    if not isinstance(feedback, Mapping):
        return set()
    raw = feedback.get("pareto_frontier")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return set()
    return {aliases.get(str(i).strip(), str(i).strip()) for i in raw if str(i).strip()}


def _rank_key(
    pair: tuple[int, str],
    ctx: tuple[Any, set[str], set[str], Mapping[str, Any] | None, str | None, Mapping[str, str]],
) -> tuple[int, int, int, float, int, int, float, int]:
    idx, slot_id = pair
    slot_map, frontier, cooled, feedback, domain, aliases = ctx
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
        -domain_rate_with_aliases(feedback, slot_id, domain, aliases),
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
    aliases = resolve_routing_slot_aliases(models)
    slot_map = index_feedback_slots(feedback, models=models, alias_map=aliases)
    blocked = cooled | quarantined_slot_ids(feedback, models=models, alias_map=aliases)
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
            domain_rate_fn=lambda fb, sid, dom: domain_rate_with_aliases(fb, sid, dom, aliases),
        )
    ctx = (slot_map, _frontier(feedback, aliases), blocked, feedback, task_domain, aliases)
    ordered = [sid for _, sid in sorted(enumerate(candidate_ids), key=lambda p: _rank_key(p, ctx))]
    return [slot_id for slot_id in ordered if slot_id not in blocked] or ordered
