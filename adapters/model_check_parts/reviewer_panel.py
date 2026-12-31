"""Reviewer verdict aggregation, eligibility/ranking helpers, and participant visibility."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from adapters.contracts import DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH
from adapters.onboarding_parts.local_roster_hygiene import load_local_roster_hygiene_policy
from adapters.quota_parts.windows import is_persisted_headroom_fresh
from adapters.transport_parts.urls import is_valid_http_endpoint
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .routing_signals import (
    RELIABLE_PASS_RATE_FLOOR,
    feedback_is_fresh,
    feedback_max_age_seconds,
    index_feedback_slots,
)

_MODERATE_PASS_FLOOR = load_local_roster_hygiene_policy().weak_pass_rate_ceiling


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


__all__ = [
    "aggregate_reviewer_verdicts",
    "extract_catalog_entries",
    "filter_runnable_models_catalog",
    "format_participants_lines",
    "format_participants_markdown",
    "resolve_eligible_reviewer_ids",
]
