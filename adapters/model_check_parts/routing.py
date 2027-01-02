"""Empirical routing-feedback, quota cooldown signals, and VRAM-aware candidate ranking."""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.contract_parts.lineage import (
    DEFAULT_LINEAGE_POLICY_PATH,
    catalog_mtime_signature,
    is_co_resident_in_vram,
    is_loopback_endpoint,
    is_model_loaded_in_vram,
    load_roster_hygiene_floors,
    resolve_sharded_catalog_path,
    shares_local_loopback_host,
)
from adapters.quota_parts.buckets import derive_bucket_key, resolve_governor_pool_key
from adapters.quota_parts.compute_cloud_policy import effective_expected_latency_ms
from adapters.quota_parts.compute_cloud_rank import (
    build_feedback_selection_meta,
    has_closed_loop_signals,
    rerank_feedback_candidates,
)
from adapters.quota_parts.compute_cloud_signals import index_feedback_slots
from adapters.quota_parts.policy import DEFAULT_RESILIENCE_CATALOG_PATH
from adapters.quota_parts.slot_faults import slot_fault_key
from adapters.quota_parts.state import empty_quota_state, load_quota_state
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import build_legacy_slot_alias_map

DEFAULT_ROUTING_FEEDBACK_PATH = Path("ledger/routing_feedback.json")
ROUTING_FEEDBACK_ENV = "MPROVEN_ROUTING_FEEDBACK_PATH"
RELIABLE_PASS_RATE_FLOOR = float(load_roster_hygiene_floors()["high_pass_keep_floor"])
_REPO_ROOT = Path(__file__).resolve().parents[2]
_COLD_LOAD_SWAP_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], float]] = {}
_DEFAULT_FEEDBACK_MAX_AGE_SECONDS = 259_200.0
_QUARANTINED_HEALTH_TIER = 3
_DOMAIN_FIELDS = ("task_domain", "domain", "suite_id")
_DEFAULT_MAX_SKILL_FP_RATE = 0.25


def _opt_float(val: Any) -> float | None:
    return float(val) if not isinstance(val, bool) and isinstance(val, int | float) else None


def _num_int(val: Any) -> int:
    return max(0, int(val)) if isinstance(val, int | float) and not isinstance(val, bool) else 0


def _num_float(val: Any, default: float) -> float:
    return float(val) if isinstance(val, int | float) and not isinstance(val, bool) else default


def _read_cold_load_swap_ms(target: Path) -> float | None:
    cache_key = os.path.abspath(target)
    sig = catalog_mtime_signature(target)
    cached = _COLD_LOAD_SWAP_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    loaded, err = load_catalog_payload(target)
    raw = loaded.get("eval_runtime_policy") if err is None and isinstance(loaded, Mapping) else None
    val = raw.get("local_cold_load_swap_fallback_ms") if isinstance(raw, Mapping) else None
    if isinstance(val, int | float) and not isinstance(val, bool) and val >= 0:
        parsed = float(val)
        _COLD_LOAD_SWAP_CACHE[cache_key] = (sig, parsed)
        return parsed
    return None


def _local_cold_load_swap_fallback_ms(path: Path = DEFAULT_LINEAGE_POLICY_PATH) -> float:
    """Read declarative ``local_cold_load_swap_fallback_ms`` from ``eval_benchmarks.json``."""
    target = resolve_sharded_catalog_path(path)
    if (found := _read_cold_load_swap_ms(target)) is not None:
        return found
    default_target = _REPO_ROOT / DEFAULT_LINEAGE_POLICY_PATH
    if (
        os.path.abspath(target) != os.path.abspath(default_target)
        and (fallback := _read_cold_load_swap_ms(default_target)) is not None
    ):
        return fallback
    raise ValueError(
        "missing declarative eval_runtime_policy.local_cold_load_swap_fallback_ms in catalogs"
    )


def feedback_cold_overhead_ms(
    slot_id: str, slot_map: Mapping[str, Mapping[str, Any]], fallback_ms: float
) -> float:
    """Return empirical cold-load overhead in ms for ``slot_id`` or median/fallback."""
    stats = slot_map.get(slot_id)
    if isinstance(stats, Mapping):
        if (oh := _opt_float(stats.get("cold_load_overhead_ms"))) is not None and oh >= 0.0:
            return oh
        warm, cold = _opt_float(stats.get("warm_p50_ms")), _opt_float(stats.get("cold_load_p50_ms"))
        if warm is not None and cold is not None and cold >= warm:
            return cold - warm
    obs = [
        oh
        for row in slot_map.values()
        if isinstance(row, Mapping)
        and (oh := _opt_float(row.get("cold_load_overhead_ms"))) is not None
        and oh > 0.0
    ]
    return float(statistics.median(obs)) if obs else max(0.0, fallback_ms)


def estimate_vram_eviction_penalty_ms(  # noqa: PLR0913
    *,
    drafter_slot_id: str,
    candidate_slot_id: str,
    drafter_endpoint: str | None,
    candidate_endpoint: str | None,
    drafter_upstream: str | None,
    candidate_upstream: str | None,
    loaded_local_models: Collection[str] | None = None,
    vram_entries: Sequence[Mapping[str, Any]] | None = None,
    vram_capacity_bytes: int | None = None,
    local_slot_ids: Collection[str] | None = None,
    slot_map: Mapping[str, Mapping[str, Any]] | None = None,
) -> float:
    """Return empirical VRAM load/eviction penalty in ms; zero when resident or remote."""
    locals_set = set(local_slot_ids or ())
    if not (is_loopback_endpoint(candidate_endpoint) or candidate_slot_id in locals_set):
        return 0.0
    shared = shares_local_loopback_host(drafter_endpoint, candidate_endpoint) or (
        candidate_slot_id in locals_set and drafter_slot_id in locals_set
    )
    if (
        shared
        and drafter_upstream
        and candidate_upstream
        and drafter_upstream.lower() == candidate_upstream.lower()
    ):
        return 0.0
    if shared:
        if is_co_resident_in_vram(
            drafter_upstream,
            candidate_upstream,
            loaded_models=loaded_local_models,
            vram_entries=vram_entries,
            vram_capacity_bytes=vram_capacity_bytes,
        ):
            return 0.0
        fb = _local_cold_load_swap_fallback_ms()
        s_map = slot_map or {}
        return round(
            feedback_cold_overhead_ms(candidate_slot_id, s_map, fb)
            + feedback_cold_overhead_ms(drafter_slot_id, s_map, fb),
            1,
        )
    if is_model_loaded_in_vram(candidate_upstream, loaded_local_models):
        return 0.0
    fb = _local_cold_load_swap_fallback_ms()
    return round(feedback_cold_overhead_ms(candidate_slot_id, slot_map or {}, fb), 1)


def _slot_quality(
    stats: Mapping[str, Any] | None,
    feedback: Mapping[str, Any] | None,
    sid: str,
    task_domain: str | None,
    domain_rate_fn: Any,
) -> float:
    raw_reqs = (
        stats.get("requests", stats.get("sample_count", 0)) if isinstance(stats, Mapping) else 0
    )
    reqs = (
        max(0, int(raw_reqs))
        if isinstance(raw_reqs, int | float) and not isinstance(raw_reqs, bool)
        else 0
    )
    raw_rate = stats.get("pass_rate") if isinstance(stats, Mapping) else None
    rate = (
        float(raw_rate)
        if isinstance(raw_rate, int | float) and not isinstance(raw_rate, bool)
        else (1.0 if reqs == 0 else 0.0)
    )
    dom = domain_rate_fn(feedback, sid, task_domain)
    return float(dom) if (task_domain and dom > 0.0) else rate


def order_candidates_with_vram(  # noqa: PLR0913
    candidate_ids: Sequence[str],
    *,
    slot_map: Mapping[str, Mapping[str, Any]],
    blocked: set[str],
    feedback: Mapping[str, Any] | None,
    task_domain: str | None,
    models: Sequence[Mapping[str, Any]] | None,
    loaded_local_models: Collection[str],
    expected_batch_size: int,
    health_tier_fn: Any,
    domain_rate_fn: Any,
) -> list[str]:
    """Rank candidates balancing empirical quality against VRAM-aware expected latency."""
    by_id = {
        str(m["model_id"]).strip(): m
        for m in (models or ())
        if isinstance(m, Mapping) and str(m.get("model_id") or "").strip()
    }

    def _vram_key(pair: tuple[int, str]) -> tuple[int, int, float, int]:
        idx, sid = pair
        stats = slot_map.get(sid)
        tier = health_tier_fn(stats) if isinstance(stats, Mapping) else 0
        quality = _slot_quality(stats, feedback, sid, task_domain, domain_rate_fn)
        eff_ms = effective_expected_latency_ms(
            sid,
            stats,
            model_entry=by_id.get(sid),
            loaded_local_models=loaded_local_models,
            expected_batch_size=expected_batch_size,
        )
        utility = round(0.75 * quality + 0.25 * (1.0 / (1.0 + eff_ms / 2000.0)), 6)
        return (int(sid in blocked), tier, -utility, idx)

    ordered = [sid for _, sid in sorted(enumerate(candidate_ids), key=_vram_key)]
    opened = [sid for sid in ordered if sid not in blocked]
    return opened or ordered


def vram_penalties_for_reviewers(
    drafter_slot_id: str,
    candidate_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
    *,
    loaded_local_models: Collection[str] | None,
    feedback: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """Compute per-reviewer VRAM eviction penalties when live residency info is available."""
    if loaded_local_models is None or drafter_slot_id not in models_by_id:
        return {}
    slot_map, d_entry = index_feedback_slots(feedback), models_by_id[drafter_slot_id]
    d_ep = str(d_entry.get("endpoint_url") or "").strip() or None
    d_up = str(d_entry.get("upstream_model") or "").strip() or None
    return {
        sid: estimate_vram_eviction_penalty_ms(
            drafter_slot_id=drafter_slot_id,
            candidate_slot_id=sid,
            drafter_endpoint=d_ep,
            candidate_endpoint=str(models_by_id[sid].get("endpoint_url") or "").strip() or None,
            drafter_upstream=d_up,
            candidate_upstream=str(models_by_id[sid].get("upstream_model") or "").strip() or None,
            loaded_local_models=loaded_local_models,
            slot_map=slot_map,
        )
        for sid in candidate_ids
        if sid in models_by_id
    }


def _skill_list_from_row(row: Mapping[str, Any]) -> list[str]:
    skills: list[str] = []
    for key in ("recommended_skill_ids", "skill_ids"):
        raw = row.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, str | bytes):
            skills.extend(str(s).strip() for s in raw if str(s).strip())
    if single := str(row.get("skill_id") or "").strip():
        skills.append(single)
    return list(dict.fromkeys(skills))


def _classify_skill_row(row: Mapping[str, Any], fp_ceiling: float) -> tuple[bool, bool]:
    status = str(row.get("binding_status") or "").strip()
    delta = row.get("skill_lift_delta")
    delta_f = (
        float(delta) if isinstance(delta, int | float) and not isinstance(delta, bool) else 0.0
    )
    fp_raw = row.get("skill_assisted_false_positive_rate", row.get("false_positive_rate"))
    fp_f = (
        float(fp_raw) if isinstance(fp_raw, int | float) and not isinstance(fp_raw, bool) else 0.0
    )
    regressed = (
        status == "needs_skill_calibration"
        or bool(row.get("needs_skill_calibration"))
        or delta_f < 0.0
        or fp_f > fp_ceiling
    )
    positive = (status == "recommended_with_skills" or delta_f > 0.0) and fp_f <= fp_ceiling
    return positive, regressed


def _iter_slot_skill_rows(feedback: Mapping[str, Any], sid: str) -> list[Mapping[str, Any]]:
    matched: list[Mapping[str, Any]] = []
    for section in ("recommended_skill_bindings", "skill_lift_profiles"):
        rows = feedback.get(section)
        if isinstance(rows, Sequence) and not isinstance(rows, str | bytes):
            matched.extend(
                row
                for row in rows
                if isinstance(row, Mapping) and str(row.get("slot_id") or "").strip() == sid
            )
    return matched


def recommended_skills_for_slot(
    slot_id: str,
    feedback: Mapping[str, Any] | None,
    *,
    max_false_positive_rate: float = _DEFAULT_MAX_SKILL_FP_RATE,
) -> list[str]:
    """Return skills with empirically positive lift and healthy FP bounds for ``slot_id``."""
    sid = slot_id.strip()
    if not sid or not isinstance(feedback, Mapping):
        return []
    fp_ceiling = max(0.0, float(max_false_positive_rate))
    recommended: list[str] = []
    regressed: set[str] = set()
    for row in _iter_slot_skill_rows(feedback, sid):
        skills = _skill_list_from_row(row)
        if not skills:
            continue
        positive, is_regressed = _classify_skill_row(row, fp_ceiling)
        if is_regressed:
            regressed.update(skills)
        elif positive:
            recommended.extend(sk for sk in skills if sk not in recommended)
    return [sk for sk in recommended if sk not in regressed]


def _healthy_set(usage: Mapping[str, Any] | None) -> set[str] | None:
    raw = usage.get("models") if isinstance(usage, Mapping) else None
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return None
    return {
        str(u["model_id"]).strip()
        for u in raw
        if isinstance(u, Mapping) and str(u.get("health_status") or "") == "healthy"
    }


def eligible_feedback_slot_ids(
    catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    usage: Mapping[str, Any] | None,
    allowed: Collection[str],
) -> tuple[list[str], dict[str, Mapping[str, Any]]]:
    """Return eligible catalog slot IDs and an indexed model-entry map."""
    raw = catalog.get("models", []) if isinstance(catalog, Mapping) else catalog
    seq = raw if isinstance(raw, Sequence) and not isinstance(raw, str | bytes) else ()
    by_id = {
        str(e["model_id"]).strip(): e
        for e in seq
        if isinstance(e, Mapping) and str(e.get("model_id") or "").strip()
    }
    healthy = _healthy_set(usage)
    return [
        mid
        for mid, entry in by_id.items()
        if str(entry.get("status", "planned")).strip() in allowed
        and (healthy is None or mid in healthy)
    ], by_id


def feedback_role_meta(
    sid: str, pinned: bool, entry: Mapping[str, Any], ranked: list[str]
) -> dict[str, Any]:
    """Build compact empirical router selection metadata for one chosen slot."""
    return {
        "model_id": sid,
        "selection_mode": "explicit" if pinned else "feedback_routed",
        "router_id": "empirical_feedback_router",
        "matched_rule_id": "routing_feedback_rank",
        "delegation_tier": entry.get("delegation_tier"),
        "fallback_chain_candidates": ranked,
    }


def resolve_routing_slot_aliases(
    models: Sequence[Mapping[str, Any]] | None = None,
    alias_map: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build ``{legacy_slot_id: canonical_model_id}`` for feedback and cooldown lookups."""
    if isinstance(alias_map, Mapping):
        return {str(k).strip(): str(v).strip() for k, v in alias_map.items() if str(k).strip()}
    if models is not None:
        return build_legacy_slot_alias_map(models)
    payload, err = load_catalog_payload(Path("catalogs/models.json"))
    return build_legacy_slot_alias_map(payload) if err is None and payload is not None else {}


def legacy_ids_for_model(model: Mapping[str, Any]) -> list[str]:
    """Return stripped ``legacy_slot_ids`` declared on one model catalog entry."""
    raw = model.get("legacy_slot_ids")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def domain_rate_with_aliases(
    feedback: Mapping[str, Any] | None,
    slot_id: str,
    domain: str | None,
    aliases: Mapping[str, str] | None = None,
) -> float:
    """Resolve per-domain pass rate for ``slot_id``, checking legacy aliases when absent."""
    if not domain or not isinstance(feedback, Mapping):
        return 0.0
    scores = feedback.get("domain_scores")
    if not isinstance(scores, Mapping):
        return 0.0
    slot = scores.get(slot_id)
    if not isinstance(slot, Mapping) and isinstance(aliases, Mapping):
        for legacy_id, canon_id in aliases.items():
            if canon_id == slot_id and isinstance(scores.get(legacy_id), Mapping):
                slot = scores[legacy_id]
                break
    row = slot.get(domain) if isinstance(slot, Mapping) else None
    if not isinstance(row, Mapping):
        return 0.0
    raw = row.get("pass_rate")
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else 0.0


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


def load_routing_feedback(
    feedback_path: Path | str | None = None, default_path: Path = DEFAULT_ROUTING_FEEDBACK_PATH
) -> dict[str, Any] | None:
    """Load an empirical routing-feedback JSON snapshot when present and valid."""
    target = Path(feedback_path) if feedback_path is not None else Path(default_path)
    if not target.is_file():
        return None
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    ok = isinstance(parsed, Mapping) and ("slot_outcomes" in parsed or "observed_usage" in parsed)
    return dict(parsed) if ok else None


def _fresh_feedback(feedback: Mapping[str, Any] | None, now: float | None) -> dict[str, Any] | None:
    moment = time.time() if now is None else float(now)
    if isinstance(feedback, Mapping) and feedback_is_fresh(
        feedback, moment, feedback_max_age_seconds()
    ):
        return dict(feedback)
    return None


def rank_candidates_with_feedback(  # noqa: PLR0913
    candidate_ids: Sequence[str],
    feedback: Mapping[str, Any] | None,
    *,
    quota_state: Mapping[str, Any] | None = None,
    models: Sequence[Mapping[str, Any]] | None = None,
    task_domain: str | None = None,
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
    now: float | None = None,
) -> list[str]:
    """Rank candidates by merged warehouse, calibration, health, VRAM latency, and headroom."""
    clean = list(dict.fromkeys(str(cid).strip() for cid in candidate_ids if str(cid).strip()))
    if not clean:
        return clean
    moment = time.time() if now is None else float(now)
    active = _fresh_feedback(feedback, moment)
    cooled = (
        cooled_slot_ids(quota_state, models, moment) if isinstance(quota_state, Mapping) else set()
    )
    ordered = (
        clean
        if (active is None and not cooled and loaded_local_models is None)
        else order_candidates(
            clean,
            active,
            cooled,
            task_domain,
            models=models,
            loaded_local_models=loaded_local_models,
            expected_batch_size=expected_batch_size,
        )
    )
    return rerank_feedback_candidates(
        ordered,
        models,
        active,
        quota_state,
        loaded_local_models=loaded_local_models,
        expected_batch_size=expected_batch_size,
        analytics_db_path=analytics_db_path,
        calibration_path=calibration_path,
    )


def resolve_feedback_for_run(  # noqa: PLR0913
    *,
    routing_feedback: Mapping[str, Any] | None = None,
    routing_feedback_path: Path | str | None = None,
    auto_probe: bool = False,
    drafter_slot_id: str | None = None,
    checker_slot_id: str | None = None,
    default_path: Path = DEFAULT_ROUTING_FEEDBACK_PATH,
) -> dict[str, Any] | None:
    """Resolve explicit or auto-loaded routing feedback when dynamic selection applies."""
    if drafter_slot_id is not None and checker_slot_id is not None:
        return None
    if isinstance(routing_feedback, Mapping):
        return _fresh_feedback(routing_feedback, None)
    path = routing_feedback_path
    if (
        path is None
        and auto_probe
        and (loaded := load_routing_feedback(None, default_path=default_path)) is not None
    ):
        return _fresh_feedback(loaded, None)
    path = isolated_default_feedback_path(default_path) if path is None else path
    return (
        None if path is None else _fresh_feedback(load_routing_feedback(path, default_path), None)
    )


def select_slots_with_feedback(  # noqa: PLR0913
    *,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    usage_snapshot: Mapping[str, Any] | None,
    feedback: Mapping[str, Any] | None,
    drafter_slot_id: str | None = None,
    checker_slot_id: str | None = None,
    allowed_model_statuses: Collection[str] = ("active", "planned"),
    prefer_distinct_checker: bool = True,
    quota_state: Mapping[str, Any] | None = None,
    task_domain: str | None = None,
    loaded_local_models: Collection[str] | None = None,
    expected_batch_size: int = 1,
    analytics_db_path: Path | str | None = None,
    calibration_path: Path | str | None = None,
    allow_same_family: bool = False,
    now: float | None = None,
) -> tuple[str, str, dict[str, Any]] | None:
    """Select drafter and checker slots via closed-loop warehouse, calibration, and feedback."""
    if drafter_slot_id and checker_slot_id:
        return None
    eligible, by_id = eligible_feedback_slot_ids(
        models_catalog, usage_snapshot, allowed_model_statuses
    )
    active = _fresh_feedback(feedback, now)
    if active is None and not has_closed_loop_signals(
        by_id, analytics_db_path=analytics_db_path, calibration_path=calibration_path
    ):
        return None
    kw: dict[str, Any] = {
        "loaded_local_models": loaded_local_models,
        "expected_batch_size": expected_batch_size,
        "analytics_db_path": analytics_db_path,
        "calibration_path": calibration_path,
    }
    ranked = rank_candidates_with_feedback(
        eligible,
        active,
        quota_state=quota_state,
        models=list(by_id.values()),
        task_domain=task_domain,
        now=now,
        **kw,
    )
    if not ranked:
        return None
    return build_feedback_selection_meta(
        drafter_slot_id=drafter_slot_id,
        checker_slot_id=checker_slot_id,
        prefer_distinct_checker=prefer_distinct_checker,
        ranked=ranked,
        by_id=by_id,
        active=active,
        quota_state=quota_state,
        role_meta_fn=feedback_role_meta,
        allow_same_family=allow_same_family,
        **kw,
    )


__all__ = [
    "DEFAULT_ROUTING_FEEDBACK_PATH",
    "RELIABLE_PASS_RATE_FLOOR",
    "ROUTING_FEEDBACK_ENV",
    "cooled_slot_ids",
    "domain_rate_with_aliases",
    "effective_expected_latency_ms",
    "eligible_feedback_slot_ids",
    "estimate_vram_eviction_penalty_ms",
    "feedback_cold_overhead_ms",
    "feedback_document",
    "feedback_is_fresh",
    "feedback_max_age_seconds",
    "feedback_role_meta",
    "index_feedback_slots",
    "isolated_default_feedback_path",
    "legacy_ids_for_model",
    "load_live_quota_state",
    "load_routing_feedback",
    "order_candidates",
    "order_candidates_with_vram",
    "quarantined_slot_ids",
    "quota_document",
    "rank_candidates_with_feedback",
    "recommended_skills_for_slot",
    "resolve_feedback_for_run",
    "resolve_routing_slot_aliases",
    "select_slots_with_feedback",
    "task_domain_from_goal",
    "vram_penalties_for_reviewers",
]
