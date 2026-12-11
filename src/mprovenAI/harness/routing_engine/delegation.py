"""Delegation-tier expansion, selection-rule matching, and acyclic fallback chains."""

from collections.abc import Mapping, Sequence
from typing import Any


def _extract_requested_delegation_tier(goal: Mapping[str, Any] | None) -> str | None:
    """Extract optional requested ``delegation_tier`` string from ``goal``."""
    if not isinstance(goal, Mapping):
        return None
    raw = goal.get("delegation_tier")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _is_local_model_slot(model: Mapping[str, Any]) -> bool:
    """Return True when a cataloged model slot executes on a local endpoint."""
    if str(model.get("privacy_tier", "")).strip() == "local_only":
        return True
    if str(model.get("tier", "")).strip() == "local":
        return True
    return str(model.get("adapter_type", "")).strip() in {"ollama", "vllm", "local_subprocess"}


def _check_delegation_tier_policy(
    model: Mapping[str, Any],
    requested_tier: str | None,
    router: Mapping[str, Any],
) -> str | None:
    """Enforce strict ``delegation_tier`` matching when enabled on ``router.delegation_policy``."""
    if requested_tier is None:
        return None
    policy = router.get("delegation_policy")
    if not isinstance(policy, Mapping) or policy.get("enforce_strict_tier") is not True:
        return None
    slot_tier = str(model.get("delegation_tier", "")).strip()
    if slot_tier != requested_tier:
        return f"delegation_tier {slot_tier or 'unspecified'} differs from strict {requested_tier}"
    return None


def _normalize_prefer_local_tiers(delegation_policy: Mapping[str, Any]) -> set[str]:
    """Extract normalized ``prefer_local_for_tiers`` strings from ``delegation_policy``."""
    raw = delegation_policy.get("prefer_local_for_tiers")
    if not isinstance(raw, list):
        return set()
    return {str(item).strip() for item in raw if isinstance(item, str) and item.strip()}


def _expand_single_tier(
    tier: str,
    fallback_map: Mapping[str, Any] | None,
    *,
    strict: bool,
) -> list[str]:
    """Return ordered fallback tier list for one delegation tier."""
    if strict or not isinstance(fallback_map, Mapping):
        return [tier]
    raw_chain = fallback_map.get(tier)
    if not isinstance(raw_chain, list) or not raw_chain:
        return [tier]
    return [tier, *(str(item).strip() for item in raw_chain if str(item).strip())]


def _expand_delegation_tier_order(
    seed_tiers: Sequence[str],
    delegation_policy: Mapping[str, Any] | None,
) -> tuple[list[str], set[str]]:
    """Expand seed delegation tiers along declarative ``delegation_policy`` fallback order."""
    policy = delegation_policy if isinstance(delegation_policy, Mapping) else {}
    strict = policy.get("enforce_strict_tier") is True
    raw_map = policy.get("tier_fallback_order")
    fallback_map = raw_map if isinstance(raw_map, Mapping) else None
    prefer_local = _normalize_prefer_local_tiers(policy)

    ordered: list[str] = []
    for raw_tier in seed_tiers:
        tier = str(raw_tier).strip()
        if not tier:
            continue
        for candidate in _expand_single_tier(tier, fallback_map, strict=strict):
            if candidate not in ordered:
                ordered.append(candidate)
    return ordered, prefer_local


def _order_tier_models(
    models: Sequence[Mapping[str, Any]],
    tier: str,
    *,
    prefer_local: bool,
) -> list[str]:
    """Return model_id strings matching ``tier``, placing local slots first when preferred."""
    matched = [m for m in models if str(m.get("delegation_tier", "")).strip() == tier]
    if prefer_local:
        matched = [
            *[m for m in matched if _is_local_model_slot(m)],
            *[m for m in matched if not _is_local_model_slot(m)],
        ]
    return [str(m["model_id"]).strip() for m in matched if str(m.get("model_id", "")).strip()]


def _slots_for_delegation_tiers(
    seed_tiers: Sequence[str],
    models: Sequence[Mapping[str, Any]],
    delegation_policy: Mapping[str, Any] | None,
) -> list[str]:
    """Discover cataloged model_id slots matching ``seed_tiers`` with local-first ordering."""
    ordered_tiers, prefer_local = _expand_delegation_tier_order(seed_tiers, delegation_policy)
    discovered: list[str] = []
    for tier in ordered_tiers:
        for slot_id in _order_tier_models(models, tier, prefer_local=tier in prefer_local):
            if slot_id not in discovered:
                discovered.append(slot_id)
    return discovered


def _rule_matches(
    rule: Mapping[str, Any],
    *,
    complexity: str,
    task_priority: str,
    context_tier: str,
    delegation_tier: str | None = None,
) -> bool:
    """Return True when all declared predicates on a router selection rule match."""
    checks: tuple[tuple[str, str | None], ...] = (
        ("when_complexity", complexity),
        ("when_priority", task_priority),
        ("when_context_tier", context_tier),
        ("when_delegation_tier", delegation_tier),
    )
    for key, actual in checks:
        allowed = rule.get(key)
        if isinstance(allowed, list) and allowed and (actual is None or actual not in allowed):
            return False
    return True


def _expand_fallback_targets(
    seed_ids: Sequence[str],
    models_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Expand seed target_slots along acyclic catalog ``fallback_chain`` edges."""
    ordered: list[str] = []
    visited: set[str] = set()
    queue: list[str] = [str(item).strip() for item in seed_ids if isinstance(item, str)]
    while queue:
        current = queue.pop(0)
        if not current or current in visited:
            continue
        visited.add(current)
        ordered.append(current)
        entry = models_by_id.get(current)
        if entry is None:
            continue
        fallbacks = entry.get("fallback_chain", [])
        if isinstance(fallbacks, list):
            for fb in fallbacks:
                if isinstance(fb, str) and fb.strip() and fb.strip() not in visited:
                    queue.append(fb.strip())
    return ordered


def _combine_rule_target_slots(
    rule: Mapping[str, Any],
    *,
    models: Sequence[Mapping[str, Any]],
    models_by_id: Mapping[str, Mapping[str, Any]],
    delegation_policy: Mapping[str, Any] | None,
) -> list[str]:
    """Merge explicit ``target_slots`` and ``target_delegation_tiers`` then expand fallbacks."""
    targets = rule.get("target_slots", [])
    seed_slots = [str(s) for s in targets] if isinstance(targets, list) else []
    raw_tiers = rule.get("target_delegation_tiers", [])
    tier_slots = (
        _slots_for_delegation_tiers(raw_tiers, models, delegation_policy)
        if isinstance(raw_tiers, list) and raw_tiers
        else []
    )
    combined = list(dict.fromkeys([*seed_slots, *tier_slots]))
    return _expand_fallback_targets(combined, models_by_id)


def _match_selection_rules(  # noqa: PLR0913
    router: Mapping[str, Any],
    *,
    complexity: str,
    task_priority: str,
    context_tier: str,
    models_by_id: Mapping[str, Mapping[str, Any]],
    models: Sequence[Mapping[str, Any]] = (),
    delegation_tier: str | None = None,
) -> tuple[str | None, list[str]]:
    """Evaluate router selection_rules in priority_order returning (rule_id, ordered_slots)."""
    delegation_policy = router.get("delegation_policy")
    raw_rules = router.get("selection_rules")
    sorted_rules = (
        sorted(
            (rule for rule in raw_rules if isinstance(rule, Mapping)),
            key=lambda item: int(item.get("priority_order", 9999)),
        )
        if isinstance(raw_rules, list)
        else []
    )
    for rule in sorted_rules:
        if _rule_matches(
            rule,
            complexity=complexity,
            task_priority=task_priority,
            context_tier=context_tier,
            delegation_tier=delegation_tier,
        ):
            expanded = _combine_rule_target_slots(
                rule,
                models=models,
                models_by_id=models_by_id,
                delegation_policy=delegation_policy,
            )
            return str(rule.get("rule_id", "matched_rule")), expanded
    if delegation_tier is not None:
        tier_slots = _slots_for_delegation_tiers([delegation_tier], models, delegation_policy)
        if tier_slots:
            return (
                f"delegation_tier:{delegation_tier}",
                _expand_fallback_targets(tier_slots, models_by_id),
            )
    return None, []
