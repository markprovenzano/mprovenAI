"""Dynamic cross-provider reviewer selection, verdict aggregation, and participant visibility."""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contract_parts.lineage import canonical_provider_key, load_roster_hygiene_floors
from adapters.contracts import DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH
from adapters.quota_parts.buckets import derive_bucket_key, derive_pool_key
from adapters.quota_parts.windows import is_persisted_headroom_fresh
from adapters.transport_parts.urls import is_valid_http_endpoint
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .constants import DEFAULT_HARNESSES_CATALOG_PATH
from .reviewer_diversity import pick_diverse_reviewers
from .routing import (
    RELIABLE_PASS_RATE_FLOOR,
    cooled_slot_ids,
    feedback_is_fresh,
    feedback_max_age_seconds,
    index_feedback_slots,
    quarantined_slot_ids,
    rank_candidates_with_feedback,
    vram_penalties_for_reviewers,
)

VALID_STAKES: tuple[str, ...] = ("low", "medium", "high")
DEFAULT_STAKES_DEPTH: dict[str, int] = {"low": 1, "medium": 2, "high": 2}
_REVIEWER_ROLES: frozenset[str] = frozenset({"mismatch_checker", "code_reviewer"})
_MODERATE_PASS_FLOOR = float(load_roster_hygiene_floors()["weak_pass_rate_ceiling"])


def _opt_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _opt_float(value: Any) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def load_default_upstream_map(
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, str]:
    """Return ``{model_id: default_upstream_model}`` from onboarding profiles."""
    raw_profiles = onboarding_profiles
    if raw_profiles is None:
        loaded, err = load_catalog_payload(DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH)
        raw_profiles = loaded if err is None else None
    if raw_profiles is None:
        return {}
    items = (
        raw_profiles.get("profiles", [])
        if isinstance(raw_profiles, Mapping)
        else list(raw_profiles)
    )
    if not isinstance(items, Sequence) or isinstance(items, str | bytes):
        return {}
    out: dict[str, str] = {}
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("entity_catalog") or "").strip() not in {"", "models.json"}:
            continue
        eid = str(item.get("entity_id") or "").strip()
        up = str(item.get("default_upstream_model") or "").strip()
        if eid and up:
            out[eid] = up
    return out


def is_configured_runnable_slot(
    entry: Mapping[str, Any], default_upstreams: Mapping[str, str] | None = None
) -> bool:
    """Return True when ``entry`` has a valid HTTP endpoint and a resolvable upstream model."""
    ep = str(entry.get("endpoint_url") or "").strip()
    if not is_valid_http_endpoint(ep):
        return False
    raw_up = entry.get("upstream_model")
    if isinstance(raw_up, str) and raw_up.strip():
        return True
    mid = str(entry.get("model_id") or "").strip()
    return bool((default_upstreams or {}).get(mid))


def live_pool_signals(
    pool_key: str,
    bucket_key: str,
    rpm: int,
    quota_state: Mapping[str, Any] | None,
    now: float,
) -> tuple[int, int, int, int, bool]:
    """Return ``(cooling, pressure, in_flight, -live_headroom, has_live_row)``."""
    if not isinstance(quota_state, Mapping):
        return (0, 0, 0, 0, False)
    pools, buckets = quota_state.get("pools"), quota_state.get("buckets")
    p_row = pools.get(pool_key) if isinstance(pools, Mapping) else None
    b_row = buckets.get(bucket_key) if isinstance(buckets, Mapping) else None
    row = p_row if isinstance(p_row, Mapping) else b_row
    if not isinstance(row, Mapping):
        return (0, 0, 0, 0, False)
    cooling = int(
        max(_opt_float(row.get("cooldown_until")), _opt_float(row.get("header_reset_until"))) > now
    )
    pressure = max(0, _opt_int(row.get("pressure_count")) or 0)
    in_flight = max(0, _opt_int(row.get("in_flight")) or 0)
    rem = _opt_int(row.get("remaining_requests")) if is_persisted_headroom_fresh(row, now) else None
    limit = _opt_int(row.get("effective_rpm_limit")) or rpm or 60
    headroom = (
        rem if rem is not None else max(0, limit - max(0, _opt_int(row.get("requests_used")) or 0))
    )
    return (cooling, pressure, in_flight, -headroom, True)


def _health_tier_from_stats(stats: Mapping[str, Any]) -> int:
    health = str(stats.get("health_status") or "healthy").strip().lower()
    reason = str(stats.get("failure_reason") or "").strip().lower()
    if health == "quarantined" or bool(stats.get("quarantined")):
        return 3
    if (
        "billing_required" in {health, reason}
        or bool(stats.get("billing_required"))
        or (_opt_int(stats.get("billing_required_hits")) or 0) > 0
    ):
        return 2
    if (
        health in {"rate_limited", "degraded", "unavailable"}
        or bool(stats.get("rate_limited"))
        or (_opt_int(stats.get("rate_limit_hits")) or 0) > 0
    ):
        return 1
    return 0


def _domain_pass_rate(feedback: Mapping[str, Any], slot_id: str, domain: str | None) -> float:
    if not domain:
        return 0.0
    scores = feedback.get("domain_scores")
    slot_scores = scores.get(slot_id) if isinstance(scores, Mapping) else None
    row = slot_scores.get(domain) if isinstance(slot_scores, Mapping) else None
    return _opt_float(row.get("pass_rate")) if isinstance(row, Mapping) else 0.0


def build_feedback_rank_context(
    feedback: Mapping[str, Any] | None, now: float
) -> tuple[bool, dict[str, dict[str, Any]], set[str]]:
    """Return ``(has_fresh_feedback, slot_map, frontier_set)`` for empirical ranking."""
    if not isinstance(feedback, Mapping) or not feedback_is_fresh(
        feedback, now, feedback_max_age_seconds()
    ):
        return False, {}, set()
    slot_map = index_feedback_slots(feedback)
    raw_frontier = feedback.get("pareto_frontier")
    frontier = (
        {str(item).strip() for item in raw_frontier if str(item).strip()}
        if isinstance(raw_frontier, Sequence) and not isinstance(raw_frontier, str | bytes)
        else set()
    )
    return bool(slot_map or frontier), slot_map, frontier


def feedback_verification_key(
    slot_id: str,
    fb_ctx: tuple[bool, Mapping[str, Mapping[str, Any]], Collection[str]],
    feedback: Mapping[str, Any] | None,
    domain: str | None,
) -> tuple[int, int, float, float]:
    """Return ``(verify_tier, not_frontier, -domain_rate, -pass_rate)``."""
    has_feedback, slot_map, frontier = fb_ctx
    if not has_feedback or not isinstance(feedback, Mapping):
        return (0, 0, 0.0, 0.0)
    stats = slot_map.get(slot_id)
    in_frontier = slot_id in frontier
    reqs = (
        max(0, _opt_int(stats.get("requests")) or _opt_int(stats.get("sample_count")) or 0)
        if isinstance(stats, Mapping)
        else 0
    )
    if (not isinstance(stats, Mapping) or reqs == 0) and not in_frontier:
        return (2, 1, 0.0, 0.0)
    health_tier = _health_tier_from_stats(stats) if isinstance(stats, Mapping) else 0
    pass_rate = (
        _opt_float(stats.get("pass_rate"))
        if isinstance(stats, Mapping) and stats.get("pass_rate") is not None
        else (1.0 if in_frontier else 0.0)
    )
    dom_rate = _domain_pass_rate(feedback, slot_id, domain)
    if health_tier == 0 and (in_frontier or pass_rate >= RELIABLE_PASS_RATE_FLOOR):
        verify_tier = 0
    elif health_tier == 0 and pass_rate >= _MODERATE_PASS_FLOOR:
        verify_tier = 1
    else:
        verify_tier = 3 + health_tier
    return (verify_tier, int(not in_frontier), -round(dom_rate, 4), -round(pass_rate, 4))


def intersect_ready_ids(
    healthy: set[str] | None, ready_slot_ids: Collection[str] | None
) -> set[str] | None:
    """Combine optional health snapshot IDs with optional explicit ready slot IDs."""
    ready_set: set[str] | None = set(healthy) if healthy is not None else None
    if ready_slot_ids is None:
        return ready_set
    clean_ready = {str(s).strip() for s in ready_slot_ids if str(s).strip()}
    if not clean_ready:
        return ready_set
    return (ready_set & clean_ready) if ready_set is not None else clean_ready


def _resolve_aggregate_outcome(distinct: set[str]) -> tuple[str, str]:
    """Map the set of reviewer verdicts to ``(verdict, agreement_status)``."""
    if "blocked" in distinct:
        return "blocked", "blocked"
    if distinct - {"approved", "changes_requested"}:
        return "unparsed", "blocked"
    if "changes_requested" in distinct:
        return "changes_requested", "disagreement_flagged"
    return "approved", "agreed"


def aggregate_reviewer_verdicts(reviews: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate one or more reviewer outcomes and surface cross-reviewer disagreement."""
    normalized = [
        {
            "slot_id": str(item.get("slot_id") or "unknown").strip() or "unknown",
            "provider": str(item.get("provider") or "unknown").strip() or "unknown",
            "verdict": str(item.get("verdict") or "unparsed").strip().lower() or "unparsed",
            "summary": str(item.get("summary") or "").strip(),
        }
        for item in reviews
        if isinstance(item, Mapping)
    ]
    if not normalized:
        return {
            "verdict": "skipped",
            "agreement_status": "blocked",
            "disagreement_detected": False,
            "summary": "Zero reviewers executed.",
            "reviewers": [],
        }
    distinct = {row["verdict"] for row in normalized}
    disagreement = len(distinct) > 1
    agg_verdict, agg_agreement = _resolve_aggregate_outcome(distinct)
    if disagreement:
        tally = ", ".join(f"{r['slot_id']} ({r['provider']}: {r['verdict']})" for r in normalized)
        summary = f"Reviewer disagreement surfaced across {len(normalized)} reviewers: {tally}."
    else:
        summary = (
            normalized[0]["summary"] or f"All {len(normalized)} reviewer(s) returned {agg_verdict}."
        )
    return {
        "verdict": agg_verdict,
        "agreement_status": agg_agreement,
        "disagreement_detected": disagreement,
        "summary": summary,
        "reviewers": normalized,
    }


def format_participants_lines(participants: Mapping[str, Any] | None) -> list[str]:
    """Render compact CLI lines showing Drafter and Reviewers (slot + provider + verdict)."""
    if not isinstance(participants, Mapping):
        return []
    lines: list[str] = []
    drafter = participants.get("drafter")
    if isinstance(drafter, Mapping) and (slot := str(drafter.get("slot_id") or "").strip()):
        lines.append(f"Drafter: {slot} ({str(drafter.get('provider') or 'unknown').strip()})")
    raw_reviewers = participants.get("reviewers")
    if isinstance(raw_reviewers, Sequence) and not isinstance(raw_reviewers, str | bytes):
        items = [
            f"{str(r.get('slot_id') or 'unknown').strip()} "
            f"({str(r.get('provider') or 'unknown').strip()}: "
            f"{str(r.get('verdict') or 'skipped').strip()})"
            for r in raw_reviewers
            if isinstance(r, Mapping) and str(r.get("slot_id") or "").strip()
        ]
        if items:
            lines.append(f"Reviewers: {', '.join(items)}")
    if participants.get("disagreement_detected"):
        lines.append("Reviewer disagreement: flagged across participating reviewers")
    return lines


def format_participants_markdown(participants: Mapping[str, Any] | None) -> list[str]:
    """Render a concise pull-request review panel section naming Drafter and Reviewers."""
    plain = format_participants_lines(participants)
    return ["", "## Review Panel", "", *(f"- {line}" for line in plain)] if plain else []


def extract_catalog_entries(
    catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None, key: str
) -> list[dict[str, Any]]:
    """Extract normalized mapping rows from either a catalog dict or a flat sequence."""
    if catalog is None:
        return []
    raw = catalog.get(key, []) if isinstance(catalog, Mapping) else list(catalog)
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def filter_runnable_models_catalog(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    allowed_model_statuses: Collection[str] = ("active", "planned"),
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Keep genuinely configured runnable slots, falling back only when none exist."""
    entries = extract_catalog_entries(models_catalog, "models")
    status_ok = [
        e for e in entries if str(e.get("status", "planned")).strip() in allowed_model_statuses
    ]
    defaults = load_default_upstream_map(onboarding_profiles)
    configured = [e for e in status_ok if is_configured_runnable_slot(e, defaults)]
    return {"models": configured or status_ok or entries}


def resolve_eligible_reviewer_ids(
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    allowed_model_statuses: Collection[str],
    ready_set: set[str] | None,
    default_upstreams: Mapping[str, str],
) -> list[str]:
    """Restrict reviewer candidates to configured runnable slots and known-ready slots."""
    status_ok = [
        mid
        for mid, entry in by_id.items()
        if str(entry.get("status", "planned")).strip() in allowed_model_statuses
    ]
    configured = [
        mid for mid in status_ok if is_configured_runnable_slot(by_id[mid], default_upstreams)
    ]
    runnable = configured or status_ok or list(by_id)
    if ready_set is None:
        return runnable
    return [mid for mid in runnable if mid in ready_set] or runnable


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
        "require_distinct_lineage": bool(pol_map.get("require_distinct_lineage", True)),
        "surface_disagreement": bool(pol_map.get("surface_disagreement", True)),
    }


def model_provider_identity(
    model: Mapping[str, Any], capabilities: Mapping[str, Mapping[str, Any]] | None = None
) -> str:
    """Resolve canonical provider identity unifying local/loopback runtimes under ``local_gpu``."""
    slot_id = str(model.get("model_id") or "").strip()
    provider = str(model.get("provider") or "").strip().lower()
    endpoint = str(model.get("endpoint_url") or "").strip() or None
    if not provider:
        family = str((capabilities or {}).get(slot_id, {}).get("provider_family") or "").strip()
        provider = (family or str(model.get("adapter_type") or "")).strip().lower()
    return canonical_provider_key(provider, slot_id=slot_id, endpoint_url=endpoint) or "unknown"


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


def _pick_diverse_reviewers(  # noqa: PLR0913
    ranked_ids: Sequence[str],
    by_id: Mapping[str, Mapping[str, Any]],
    capabilities: Mapping[str, Mapping[str, Any]],
    *,
    drafter_slot_id: str,
    count: int,
    require_distinct_provider: bool,
    require_distinct_pool: bool,
    require_distinct_lineage: bool = True,
    require_distinct_family: bool = True,
    allow_same_family: bool = False,
    drafter_upstream: str | None = None,
    default_upstreams: Mapping[str, str] | None = None,
    explicit_checker_slot_id: str | None = None,
) -> list[dict[str, Any]]:
    """Delegate greedy provider, pool, lineage, and canonical-family diverse selection."""
    return pick_diverse_reviewers(
        ranked_ids,
        by_id,
        provider_fn=lambda model: model_provider_identity(model, capabilities),
        pool_fn=model_pool_key,
        drafter_slot_id=drafter_slot_id,
        count=count,
        require_distinct_provider=require_distinct_provider,
        require_distinct_pool=require_distinct_pool,
        require_distinct_lineage=require_distinct_lineage,
        require_distinct_family=require_distinct_family,
        allow_same_family=allow_same_family,
        drafter_upstream=drafter_upstream,
        default_upstreams=default_upstreams,
        explicit_checker_slot_id=explicit_checker_slot_id,
    )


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
    require_distinct_lineage: bool = True,
    require_distinct_family: bool = True,
    allow_same_family: bool = False,
    drafter_upstream: str | None = None,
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
    default_upstreams = load_default_upstream_map(onboarding_profiles)
    eligible = resolve_eligible_reviewer_ids(
        by_id,
        allowed_model_statuses=allowed_model_statuses,
        ready_set=ready_set,
        default_upstreams=default_upstreams,
    )
    pool = [mid for mid in eligible if _has_reviewer_role(mid, capabilities)] or eligible
    base_ranked = rank_candidates_with_feedback(
        pool,
        feedback,
        quota_state=quota_state,
        models=models,
        task_domain=task_domain,
        loaded_local_models=loaded_local_models,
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
        require_distinct_lineage=require_distinct_lineage,
        require_distinct_family=require_distinct_family,
        allow_same_family=allow_same_family,
        drafter_upstream=drafter_upstream,
        default_upstreams=default_upstreams,
        explicit_checker_slot_id=explicit_checker_slot_id,
    )


__all__ = [
    "DEFAULT_STAKES_DEPTH",
    "VALID_STAKES",
    "aggregate_reviewer_verdicts",
    "build_feedback_rank_context",
    "extract_catalog_entries",
    "feedback_verification_key",
    "filter_runnable_models_catalog",
    "format_participants_lines",
    "format_participants_markdown",
    "intersect_ready_ids",
    "is_configured_runnable_slot",
    "live_pool_signals",
    "load_default_upstream_map",
    "model_pool_key",
    "model_provider_identity",
    "pool_headroom_rank",
    "resolve_eligible_reviewer_ids",
    "resolve_reviewer_policy",
    "select_cross_provider_reviewers",
]
