"""Dynamic cross-provider reviewer selection, verdict aggregation, and participant visibility."""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .constants import DEFAULT_HARNESSES_CATALOG_PATH
from .feedback_routing import rank_candidates_with_feedback
from .reviewer_panel import (
    aggregate_reviewer_verdicts,
    build_feedback_rank_context,
    extract_catalog_entries,
    feedback_verification_key,
    filter_runnable_models_catalog,
    format_participants_lines,
    format_participants_markdown,
    intersect_ready_ids,
    live_pool_signals,
    load_default_upstream_map,
    resolve_eligible_reviewer_ids,
)
from .routing_signals import cooled_slot_ids, quarantined_slot_ids
from .vram_routing import vram_penalties_for_reviewers

VALID_STAKES: tuple[str, ...] = ("low", "medium", "high")
DEFAULT_STAKES_DEPTH: dict[str, int] = {"low": 1, "medium": 2, "high": 2}
_REVIEWER_ROLES: frozenset[str] = frozenset({"mismatch_checker", "code_reviewer"})


def _capabilities_index(
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> dict[str, Mapping[str, Any]]:
    if isinstance(model_capabilities, Mapping) and "model_capabilities" not in model_capabilities:
        return {
            str(k).strip(): v
            for k, v in model_capabilities.items()
            if str(k).strip() and isinstance(v, Mapping)
        }
    return {
        str(entry["model_id"]).strip(): entry
        for entry in extract_catalog_entries(model_capabilities, "model_capabilities")
        if str(entry.get("model_id") or "").strip()
    }


def _depth_from_policy(policy: Mapping[str, Any]) -> dict[str, int]:
    raw_depth = policy.get("stakes_depth")
    if not isinstance(raw_depth, Mapping):
        return dict(DEFAULT_STAKES_DEPTH)
    return {
        level: val
        if isinstance((val := raw_depth.get(level)), int) and not isinstance(val, bool) and val >= 1
        else DEFAULT_STAKES_DEPTH[level]
        for level in VALID_STAKES
    }


def resolve_reviewer_policy(
    harness_id: str = "dev",
    *,
    stakes: str | None = None,
    harnesses_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    harnesses_catalog_path: Path | None = None,
) -> dict[str, Any]:
    """Resolve stakes-based reviewer depth and diversity settings from ``harnesses.json``."""
    catalog = harnesses_catalog
    if catalog is None:
        loaded, err = load_catalog_payload(harnesses_catalog_path or DEFAULT_HARNESSES_CATALOG_PATH)
        catalog = loaded if err is None else None
    profile = next(
        (
            e
            for e in extract_catalog_entries(catalog, "harnesses")
            if str(e.get("harness_id") or "").strip() == harness_id
        ),
        {},
    )
    policy = profile.get("reviewer_policy")
    pol_map = policy if isinstance(policy, Mapping) else {}
    depth_map = _depth_from_policy(pol_map)
    default_stakes = str(pol_map.get("default_stakes") or "low").strip().lower()
    if default_stakes not in VALID_STAKES:
        default_stakes = "low"
    chosen = str(stakes or "").strip().lower()
    eff_stakes = chosen if chosen in VALID_STAKES else default_stakes
    return {
        "harness_id": harness_id,
        "stakes": eff_stakes,
        "reviewer_count": depth_map[eff_stakes],
        "stakes_depth": depth_map,
        "require_distinct_provider": bool(pol_map.get("require_distinct_provider", True)),
        "require_distinct_pool": bool(pol_map.get("require_distinct_pool", True)),
        "surface_disagreement": bool(pol_map.get("surface_disagreement", True)),
    }


def model_provider_identity(
    model: Mapping[str, Any], capabilities: Mapping[str, Mapping[str, Any]] | None = None
) -> str:
    """Resolve canonical provider identity from catalog metadata with zero hardcoded names."""
    slot_id = str(model.get("model_id") or "").strip()
    provider = str(model.get("provider") or "").strip().lower()
    if provider:
        return provider
    family = str((capabilities or {}).get(slot_id, {}).get("provider_family") or "").strip().lower()
    return family or str(model.get("adapter_type") or "unknown").strip().lower() or "unknown"


def model_pool_key(model: Mapping[str, Any]) -> str:
    """Derive the shared quota pool key for ``model`` from catalog transport attributes."""
    ep, sec, exp = model.get("endpoint_url"), model.get("secret_ref"), model.get("quota_pool_key")
    return derive_pool_key(
        provider=str(model.get("provider") or ""),
        endpoint_url=ep if isinstance(ep, str) else None,
        secret_ref=sec if isinstance(sec, str) else None,
        quota_pool_key=exp if isinstance(exp, str) else None,
    )


def _model_bucket_key(model: Mapping[str, Any]) -> str:
    ep, sec, exp = model.get("endpoint_url"), model.get("secret_ref"), model.get("quota_bucket_key")
    return derive_bucket_key(
        provider=str(model.get("provider") or ""),
        endpoint_url=ep if isinstance(ep, str) else None,
        secret_ref=sec if isinstance(sec, str) else None,
        quota_bucket_key=exp if isinstance(exp, str) else None,
    )


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def pool_headroom_rank(
    model: Mapping[str, Any], quota_state: Mapping[str, Any] | None, now: float
) -> tuple[int, int, int, int]:
    """Return a sort key preferring open pools with lower pressure and higher remaining headroom."""
    rpm = _opt_int(model.get("rpm_limit")) or 0
    cooling, pressure, in_flight, neg_headroom, has_live = live_pool_signals(
        model_pool_key(model), _model_bucket_key(model), rpm, quota_state, now
    )
    return (cooling, pressure, in_flight, neg_headroom if has_live else -rpm)


def _healthy_ids(usage_snapshot: Mapping[str, Any] | None) -> set[str] | None:
    raw = usage_snapshot.get("models") if isinstance(usage_snapshot, Mapping) else None
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return None
    return {
        str(m["model_id"]).strip()
        for m in raw
        if isinstance(m, Mapping) and str(m.get("health_status") or "") == "healthy"
    }


def _has_reviewer_role(slot_id: str, capabilities: Mapping[str, Mapping[str, Any]]) -> bool:
    roles = capabilities.get(slot_id, {}).get("workflow_roles")
    if not isinstance(roles, Sequence) or isinstance(roles, str | bytes) or not roles:
        return True
    return any(str(role).strip() in _REVIEWER_ROLES for role in roles)


def _diversity_passes(distinct_provider: bool, distinct_pool: bool) -> list[tuple[bool, bool, str]]:
    passes: list[tuple[bool, bool, str]] = []
    if distinct_provider and distinct_pool:
        passes.append((True, True, "distinct_provider_and_pool"))
    if distinct_provider:
        passes.append((True, False, "distinct_provider"))
    if distinct_pool:
        passes.append((False, True, "distinct_pool"))
    return [*passes, (False, False, "distinct_slot")]


def _pick_diverse_reviewers(  # noqa: PLR0913
    ranked_ids: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    capabilities: Mapping[str, Mapping[str, Any]],
    *,
    drafter_slot_id: str,
    count: int,
    require_distinct_provider: bool,
    require_distinct_pool: bool,
    explicit_checker_slot_id: str | None = None,
) -> list[dict[str, Any]]:
    """Greedily pick ``count`` reviewers maximizing provider and shared-pool diversity."""
    selected: list[dict[str, Any]] = []
    used_slots: set[str] = {drafter_slot_id} if drafter_slot_id else set()
    used_provs: set[str] = set()
    used_pools: set[str] = set()
    if drafter_slot_id in by_id:
        used_provs.add(model_provider_identity(by_id[drafter_slot_id], capabilities))
        used_pools.add(model_pool_key(by_id[drafter_slot_id]))

    def _add(slot_id: str, reason: str) -> None:
        model = by_id.get(slot_id, {"model_id": slot_id})
        prov, pool = model_provider_identity(model, capabilities), model_pool_key(model)
        up = str(model.get("upstream_model") or "").strip()
        selected.append(
            {
                "slot_id": slot_id,
                "provider": prov,
                "pool_key": pool,
                "upstream_model": up,
                "selection_reason": reason,
            }
        )
        used_slots.add(slot_id)
        used_provs.add(prov)
        used_pools.add(pool)

    if pinned := (explicit_checker_slot_id or "").strip():
        _add(pinned, "explicit")
    for need_prov, need_pool, reason in _diversity_passes(
        require_distinct_provider, require_distinct_pool
    ):
        for slot_id in ranked_ids:
            if len(selected) >= count:
                return selected
            if slot_id in used_slots:
                continue
            model = by_id[slot_id]
            prov_ok = (
                not need_prov or model_provider_identity(model, capabilities) not in used_provs
            )
            pool_ok = not need_pool or model_pool_key(model) not in used_pools
            if prov_ok and pool_ok:
                _add(slot_id, reason)
    return selected


def _reviewer_sort_key(
    slot_id: str, model: Mapping[str, Any], rank_ctx: Mapping[str, Any]
) -> tuple[Any, ...]:
    """Rank verified Pareto/feedback slots above untested slots while avoiding pool/VRAM cost."""
    rpm = _opt_int(model.get("rpm_limit")) or 0
    cooling, pressure, in_flight, neg_headroom, has_live = live_pool_signals(
        model_pool_key(model),
        _model_bucket_key(model),
        rpm,
        rank_ctx["quota_state"],
        rank_ctx["moment"],
    )
    verify_tier, not_frontier, neg_dom, neg_pass = feedback_verification_key(
        slot_id, rank_ctx["fb_ctx"], rank_ctx["feedback"], rank_ctx["domain"]
    )
    vram_pen = float((rank_ctx.get("vram_penalties") or {}).get(slot_id, 0.0))
    return (
        int(slot_id in rank_ctx["blocked"]),
        cooling,
        pressure,
        int(vram_pen > 0.0),
        verify_tier,
        not_frontier,
        neg_dom,
        neg_pass,
        vram_pen,
        in_flight,
        neg_headroom if has_live else 0,
        rank_ctx["rank_pos"][slot_id],
    )


def select_cross_provider_reviewers(  # noqa: PLR0913
    *,
    drafter_slot_id: str,
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    feedback: Mapping[str, Any] | None = None,
    quota_state: Mapping[str, Any] | None = None,
    usage_snapshot: Mapping[str, Any] | None = None,
    ready_slot_ids: Collection[str] | None = None,
    allowed_model_statuses: Collection[str] = ("active", "planned"),
    count: int = 1,
    require_distinct_provider: bool = True,
    require_distinct_pool: bool = True,
    task_domain: str | None = None,
    explicit_checker_slot_id: str | None = None,
    loaded_local_models: Collection[str] | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Select ``count`` runnable reviewers ranked by Pareto feedback, VRAM cost, and headroom."""
    moment = time.time() if now is None else float(now)
    models = extract_catalog_entries(models_catalog, "models")
    by_id = {str(m["model_id"]).strip(): m for m in models if str(m.get("model_id") or "").strip()}
    if not by_id:
        return []
    capabilities = _capabilities_index(model_capabilities)
    ready_set = intersect_ready_ids(_healthy_ids(usage_snapshot), ready_slot_ids)
    eligible = resolve_eligible_reviewer_ids(
        by_id,
        allowed_model_statuses=allowed_model_statuses,
        ready_set=ready_set,
        default_upstreams=load_default_upstream_map(onboarding_profiles),
    )
    pool = [mid for mid in eligible if _has_reviewer_role(mid, capabilities)] or eligible
    base_ranked = rank_candidates_with_feedback(
        pool,
        feedback,
        quota_state=quota_state,
        models=models,
        task_domain=task_domain,
        now=moment,
    )
    d_id = (drafter_slot_id or "").strip()
    rank_ctx: dict[str, Any] = {
        "blocked": cooled_slot_ids(quota_state, models, moment) | quarantined_slot_ids(feedback),
        "quota_state": quota_state,
        "moment": moment,
        "fb_ctx": build_feedback_rank_context(feedback, moment),
        "feedback": feedback,
        "domain": task_domain,
        "vram_penalties": vram_penalties_for_reviewers(
            d_id, base_ranked, by_id, loaded_local_models=loaded_local_models, feedback=feedback
        ),
        "rank_pos": {sid: idx for idx, sid in enumerate(base_ranked)},
    }
    ranked = sorted(base_ranked, key=lambda sid: _reviewer_sort_key(sid, by_id[sid], rank_ctx))
    return _pick_diverse_reviewers(
        ranked,
        by_id,
        capabilities,
        drafter_slot_id=d_id,
        count=max(1, int(count)),
        require_distinct_provider=require_distinct_provider,
        require_distinct_pool=require_distinct_pool,
        explicit_checker_slot_id=explicit_checker_slot_id,
    )


__all__ = [
    "DEFAULT_STAKES_DEPTH",
    "VALID_STAKES",
    "aggregate_reviewer_verdicts",
    "filter_runnable_models_catalog",
    "format_participants_lines",
    "format_participants_markdown",
    "model_pool_key",
    "model_provider_identity",
    "pool_headroom_rank",
    "resolve_reviewer_policy",
    "select_cross_provider_reviewers",
]
