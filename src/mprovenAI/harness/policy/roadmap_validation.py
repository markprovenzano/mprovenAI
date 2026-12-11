"""Roadmap prioritization policy defaults, validation, and defensive loading."""

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.policy.constants import (
    DEFAULT_ROADMAP_PRIORITIZATION_POLICY,
    MAX_DEPENDENCY_BLOCKED_PENALTY,
    PRIORITY_SIGNAL_KEYS,
    ROADMAP_CATALOG_PATH,
    VALID_PRIORITY_TIE_BREAKERS,
    WEIGHT_SUM_TOLERANCE,
)
from mprovenAI.harness.policy.support import _load_json_dict

_KEBAB_SLUG = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_SLICE_REF = re.compile(r"^(?:[a-z][a-z0-9]*(?:-[a-z0-9]+)*|\d+(?:\.\d+)+)$")
_TRIGGER_OPERATORS = frozenset({">=", ">", "<=", "<", "=="})
_TRIGGER_FIELDS = frozenset({"metric", "operator", "threshold", "rationale"})


def _is_unit_number(value: Any) -> bool:
    """Return True when ``value`` is a non-boolean float or int in [0.0, 1.0]."""
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0.0 <= float(value) <= 1.0
    )


def _merge_prioritization_policy(policy: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge an optional catalog prioritization policy onto schema-valid defaults."""
    merged = dict(DEFAULT_ROADMAP_PRIORITIZATION_POLICY)
    merged["weights"] = dict(DEFAULT_ROADMAP_PRIORITIZATION_POLICY["weights"])
    if not isinstance(policy, Mapping):
        return merged
    for key, value in policy.items():
        if key == "weights" and isinstance(value, Mapping):
            merged["weights"] = dict(value)
        else:
            merged[key] = value
    return merged


def _validate_policy_weights(weights: Any) -> list[str]:
    """Verify prioritization_policy weights cover all signal keys and sum to 1.0."""
    if not isinstance(weights, Mapping):
        return ["prioritization_policy: missing or invalid 'weights' object"]
    errors: list[str] = []
    total = 0.0
    for key in PRIORITY_SIGNAL_KEYS:
        raw = weights.get(key)
        if isinstance(raw, int | float) and not isinstance(raw, bool) and 0.0 <= float(raw) <= 1.0:
            total += float(raw)
        else:
            errors.append(f"prioritization_policy.weights.{key}: expected number in [0.0, 1.0]")
    if not errors and abs(total - 1.0) > WEIGHT_SUM_TOLERANCE:
        errors.append(f"prioritization_policy.weights: weights must sum to 1.0 (got {total:.4f})")
    return errors


def _slice_label(entry: Mapping[str, Any], label: str) -> str:
    """Return a stable ``label (slice_id)`` prefix for contract errors."""
    slice_id = str(entry.get("slice_id", "")).strip() or "<missing_slice_id>"
    return f"{label} ({slice_id})"


def _validate_slice_refs(entry: Mapping[str, Any], label: str) -> list[str]:
    """Require slug or legacy dotted ids on ``slice_id``, ``epic``, and dependencies."""
    prefix = _slice_label(entry, label)
    errors: list[str] = []
    raw_id = entry.get("slice_id")
    if not isinstance(raw_id, str) or _SLICE_REF.fullmatch(raw_id) is None:
        errors.append(f"{prefix}: slice_id must be a kebab-case slug or dotted milestone id")
    epic = entry.get("epic")
    if "epic" in entry and (not isinstance(epic, str) or _KEBAB_SLUG.fullmatch(epic) is None):
        errors.append(f"{prefix}: epic must be a lowercase kebab-case slug")
    raw_deps = entry.get("dependencies", [])
    if isinstance(raw_deps, list):
        for dep in raw_deps:
            if not isinstance(dep, str) or _SLICE_REF.fullmatch(dep) is None:
                errors.append(
                    f"{prefix}: dependency {dep!r} must be a kebab-case slug or dotted milestone id"
                )
    return errors


def _validate_one_trigger(prefix: str, index: int, trigger: Any) -> list[str]:
    """Validate one activation trigger object."""
    field = f"{prefix}: activation_triggers[{index}]"
    if not isinstance(trigger, Mapping):
        return [f"{field} must be an object"]
    errors: list[str] = []
    metric = trigger.get("metric")
    if not isinstance(metric, str) or not metric.strip():
        errors.append(f"{field}.metric must be a non-blank string")
    if trigger.get("operator") not in _TRIGGER_OPERATORS:
        errors.append(f"{field}.operator must be one of >=, >, <=, <, ==")
    threshold = trigger.get("threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, int | float):
        errors.append(f"{field}.threshold must be a number")
    rationale = trigger.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        errors.append(f"{field}.rationale must be a non-blank string")
    extra = sorted(set(trigger) - _TRIGGER_FIELDS)
    if extra:
        errors.append(f"{field} unexpected fields {extra}")
    return errors


def _validate_activation_triggers(entry: Mapping[str, Any], label: str) -> list[str]:
    """Validate optional machine-readable promotion criteria."""
    if "activation_triggers" not in entry:
        return []
    prefix = _slice_label(entry, label)
    triggers = entry.get("activation_triggers")
    if not isinstance(triggers, list) or not triggers:
        return [f"{prefix}: activation_triggers must be a non-empty array"]
    errors: list[str] = []
    for index, trigger in enumerate(triggers):
        errors.extend(_validate_one_trigger(prefix, index, trigger))
    return errors


def validate_roadmap_slice_contracts(
    slices: Sequence[Mapping[str, Any]],
    *,
    label: str = "roadmap",
) -> list[str]:
    """Validate slug or legacy slice ids, epic slugs, and activation triggers."""
    errors: list[str] = []
    for entry in slices:
        if isinstance(entry, Mapping):
            errors.extend(_validate_slice_refs(entry, label))
            errors.extend(_validate_activation_triggers(entry, label))
    return errors


def _validate_slice_priority_signals(entry: Mapping[str, Any]) -> list[str]:
    """Validate optional priority_signals fields and deferred-tier alignment on one slice."""
    slice_id = str(entry.get("slice_id", "")).strip() or "<missing_slice_id>"
    signals = entry.get("priority_signals")
    if signals is None:
        return []
    if not isinstance(signals, Mapping):
        return [f"roadmap ({slice_id}): priority_signals must be an object"]
    errors: list[str] = []
    for key in PRIORITY_SIGNAL_KEYS:
        if not _is_unit_number(signals.get(key)):
            errors.append(f"roadmap ({slice_id}): priority_signals.{key} expected number in [0, 1]")
    status = str(entry.get("status", "")).strip()
    tier = str(signals.get("priority_tier", "")).strip()
    if status == "deferred" and tier != "deferred":
        errors.append(f"roadmap ({slice_id}): deferred slice requires priority_tier='deferred'")
    if status != "deferred" and tier == "deferred":
        errors.append(
            f"roadmap ({slice_id}): non-deferred slice cannot use priority_tier='deferred'"
        )
    return errors


def validate_roadmap_prioritization_policy(
    policy: Mapping[str, Any],
    slices: Sequence[Mapping[str, Any]] = (),
) -> list[str]:
    """Validate roadmap prioritization_policy weights, tie-breaker, and slice signals."""
    errors = _validate_policy_weights(policy.get("weights"))
    tie_breaker = str(policy.get("tie_breaker", "")).strip()
    if tie_breaker not in VALID_PRIORITY_TIE_BREAKERS:
        errors.append(
            f"prioritization_policy.tie_breaker {tie_breaker!r} outside "
            f"{sorted(VALID_PRIORITY_TIE_BREAKERS)}"
        )
    penalty = policy.get("dependency_blocked_penalty", 0.5)
    if (
        not isinstance(penalty, int | float)
        or isinstance(penalty, bool)
        or not (0.0 <= float(penalty) <= MAX_DEPENDENCY_BLOCKED_PENALTY)
    ):
        errors.append("prioritization_policy.dependency_blocked_penalty must be in [0.0, 2.0]")
    for entry in slices:
        if isinstance(entry, Mapping):
            errors.extend(_validate_slice_priority_signals(entry))
    return errors


def load_roadmap_prioritization_policy(
    path: Path = ROADMAP_CATALOG_PATH,
) -> tuple[dict[str, Any], list[str]]:
    """Defensively load and validate ``prioritization_policy`` from ``catalogs/roadmap.json``."""
    data, load_error = _load_json_dict(path)
    if load_error is not None or data is None:
        return _merge_prioritization_policy(None), [load_error or f"unable to load {path}"]
    raw_policy = data.get("prioritization_policy")
    if raw_policy is None:
        return _merge_prioritization_policy(None), []
    if not isinstance(raw_policy, Mapping):
        return _merge_prioritization_policy(None), [f"{path}: prioritization_policy must be object"]
    raw_slices = data.get("slices", [])
    slices = (
        [item for item in raw_slices if isinstance(item, Mapping)]
        if isinstance(raw_slices, list)
        else []
    )
    policy = _merge_prioritization_policy(raw_policy)
    return policy, validate_roadmap_prioritization_policy(policy, slices)
