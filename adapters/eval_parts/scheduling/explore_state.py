"""Persistent exploration rotation state, 24h degraded cooldowns, and long-cooling slot filters."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.contracts import parse_secret_ref
from adapters.eval_parts.execution.modality import (
    load_non_chat_modality_patterns,
    load_non_chat_model_patterns,
    normalize_legacy_non_chat_patterns,
    normalize_modality_patterns,
)
from adapters.eval_parts.faults.runtime_exclusions import (
    active_runtime_exclusion_keys,
    parse_runtime_exclusions,
    record_runtime_exclusion,
)
from adapters.model_check_parts.fault_attribution import (
    INTERNAL_FAULT_CLASSES,
    is_non_chat_endpoint_error,
)
from adapters.quota import peek_slot_cooldown_detail
from adapters.quota_engine.compat_bridge import (
    engine_slot_cooldown_detail,
    provider_has_account_wide_windows,
    shared_quota_engine,
)
from adapters.quota_parts.buckets import (
    derive_bucket_key,
    derive_pool_key,
    endpoint_host,
    safe_bucket_token,
)
from adapters.quota_parts.slot_faults import slot_fault_key
from adapters.quota_parts.trickle import (
    resolve_degraded_model_cooldown_seconds,
    resolve_sweep_cooldown_skip_seconds,
)
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_EXPLORE_STATE_PATH = Path("ledger/explore_state.json")

LEGACY_EXPLORE_ROTATION_STATE_PATH = Path("ledger/explore_rotation_state.json")

EXPLORE_STATE_ENV = "MPROVEN_EXPLORE_STATE_PATH"

EXPLORE_ROTATION_STATE_ENV = "MPROVEN_EXPLORE_ROTATION_STATE_PATH"

DEGRADED_COOLDOWN_SECONDS = int(resolve_degraded_model_cooldown_seconds())


def degraded_cooldown_key(provider: str, upstream_model: str) -> str:
    """Build canonical key ``provider|upstream_model`` for degraded cooldown tracking."""
    return f"{provider.strip().lower()}|{upstream_model.strip().lower()}"


def resolve_explore_state_path(
    state_path: Path | str | None, workspace_root: Path | None = None
) -> Path | None:
    """Resolve persistent ``ledger/explore_state.json`` path strictly outside ``catalogs/``."""
    if state_path is not None:
        return Path(state_path)
    for env_key in (EXPLORE_STATE_ENV, EXPLORE_ROTATION_STATE_ENV):
        if override := os.environ.get(env_key, "").strip():
            return Path(override)
    if "unittest" in sys.modules:
        return None
    root = workspace_root or Path(".")
    primary = root / DEFAULT_EXPLORE_STATE_PATH
    if primary.is_file():
        return primary
    legacy = root / LEGACY_EXPLORE_ROTATION_STATE_PATH
    return legacy if legacy.is_file() else primary


def _parse_degraded_map(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for key, val in raw.items():
        if not isinstance(val, Mapping):
            continue
        until = val.get("cooldown_until")
        if isinstance(until, bool) or not isinstance(until, int | float):
            continue
        prov = str(val.get("provider") or "").strip()
        up = str(val.get("upstream_model") or "").strip()
        canon_key = degraded_cooldown_key(prov, up) if prov and up else str(key).strip().lower()
        if not canon_key:
            continue
        cleaned[canon_key] = {
            "provider": prov,
            "upstream_model": up,
            "fault_class": str(val.get("fault_class") or "UPSTREAM_PROVIDER_FAULT"),
            "cooldown_until": float(until),
            "recorded_at_utc": str(val.get("recorded_at_utc") or ""),
            "reason": str(val.get("reason") or ""),
        }
    return cleaned


def _parse_cleared_retired(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    cleaned: list[str] = []
    for item in raw:
        text = str(item).strip().lower()
        if text and "|" in text and text not in cleaned:
            cleaned.append(text)
    return sorted(cleaned)


def load_explore_state(path: Path | None) -> dict[str, Any]:
    """Load persisted cursors, degraded cooldowns, runtime exclusions, and retired clearances."""
    empty: dict[str, Any] = {
        "version": 2,
        "cursors": {},
        "provider_cursor": 0,
        "degraded_cooldowns": {},
        "runtime_exclusions": {},
        "cleared_retired_models": [],
    }
    if path is None or not path.is_file():
        return empty
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(parsed, Mapping):
        return empty
    raw_cursors = parsed.get("cursors")
    cursors = (
        {
            str(k): max(0, int(v))
            for k, v in raw_cursors.items()
            if isinstance(v, int) and not isinstance(v, bool)
        }
        if isinstance(raw_cursors, Mapping)
        else {}
    )
    raw_pc = parsed.get("provider_cursor", 0)
    provider_cursor = (
        max(0, int(raw_pc)) if isinstance(raw_pc, int) and not isinstance(raw_pc, bool) else 0
    )
    return {
        "version": 2,
        "cursors": cursors,
        "provider_cursor": provider_cursor,
        "degraded_cooldowns": _parse_degraded_map(parsed.get("degraded_cooldowns")),
        "runtime_exclusions": parse_runtime_exclusions(parsed.get("runtime_exclusions")),
        "cleared_retired_models": _parse_cleared_retired(parsed.get("cleared_retired_models")),
    }


def save_explore_state(path: Path | None, state: Mapping[str, Any]) -> None:
    """Atomically write redacted exploration rotation and cooldown state outside ``catalogs/``."""
    if path is None:
        return
    if "catalogs" in [part.lower() for part in path.resolve().parts]:
        raise ValueError(f"explore state path must stay outside catalogs/: {path}")
    raw_pc = state.get("provider_cursor", 0)
    provider_cursor = (
        max(0, int(raw_pc)) if isinstance(raw_pc, int) and not isinstance(raw_pc, bool) else 0
    )
    payload = redact_payload_values(
        {
            "version": 2,
            "cursors": dict(state.get("cursors") or {}),
            "provider_cursor": provider_cursor,
            "degraded_cooldowns": dict(state.get("degraded_cooldowns") or {}),
            "runtime_exclusions": dict(state.get("runtime_exclusions") or {}),
            "cleared_retired_models": _parse_cleared_retired(
                list(state.get("cleared_retired_models") or ())
            ),
        },
        redact_pii=True,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(dict(payload), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def active_degraded_cooldown_keys(
    state: Mapping[str, Any], *, now: float | None = None
) -> set[tuple[str, str]]:
    """Return ``(provider_lower, upstream_lower)`` pairs whose 24h cooldown is still active."""
    moment = time.time() if now is None else float(now)
    raw = state.get("degraded_cooldowns")
    if not isinstance(raw, Mapping):
        return set()
    active: set[tuple[str, str]] = set()
    for key, entry in raw.items():
        if not isinstance(entry, Mapping):
            continue
        until = entry.get("cooldown_until")
        if isinstance(until, bool) or not isinstance(until, int | float) or float(until) <= moment:
            continue
        prov = str(entry.get("provider") or "").strip().lower()
        up = str(entry.get("upstream_model") or "").strip().lower()
        if prov and up:
            active.add((prov, up))
        elif "|" in str(key):
            p_part, u_part = str(key).split("|", 1)
            if p_part.strip() and u_part.strip():
                active.add((p_part.strip().lower(), u_part.strip().lower()))
    return active


def record_degraded_cooldown(  # noqa: PLR0913
    state: dict[str, Any],
    *,
    provider: str,
    upstream_model: str,
    reason: str = "",
    fault_class: str = "UPSTREAM_PROVIDER_FAULT",
    now: float | None = None,
    ttl_seconds: int = DEGRADED_COOLDOWN_SECONDS,
) -> bool:
    """Persist a 24-hour degraded-model cooldown entry on ``state``."""
    clean_prov, clean_up = provider.strip(), upstream_model.strip()
    if not clean_prov or not clean_up:
        return False
    moment = time.time() if now is None else float(now)
    bucket = state.setdefault("degraded_cooldowns", {})
    if not isinstance(bucket, dict):
        bucket = {}
        state["degraded_cooldowns"] = bucket
    bucket[degraded_cooldown_key(clean_prov, clean_up)] = {
        "provider": clean_prov,
        "upstream_model": clean_up,
        "fault_class": fault_class.strip() or "UPSTREAM_PROVIDER_FAULT",
        "cooldown_until": round(moment + max(1, int(ttl_seconds)), 3),
        "recorded_at_utc": datetime.fromtimestamp(moment, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reason": reason.strip()[:240],
    }
    return True


def clear_degraded_cooldown(state: dict[str, Any], *, provider: str, upstream_model: str) -> bool:
    """Clear a cooldown entry when a re-probed model recovers and passes."""
    bucket = state.get("degraded_cooldowns")
    if not isinstance(bucket, dict):
        return False
    key = degraded_cooldown_key(provider, upstream_model)
    return bucket.pop(key, None) is not None


def cleared_retired_keys(
    state: Mapping[str, Any], extra_cleared: Sequence[str] | None = None
) -> set[tuple[str, str]]:
    """Return explicitly cleared ``(provider_lower, upstream_lower)`` retired-recovery keys."""
    pairs: set[tuple[str, str]] = set()
    sources: list[Any] = [*(state.get("cleared_retired_models") or ()), *(extra_cleared or ())]
    for raw in sources:
        text = str(raw).strip().lower()
        if "|" not in text:
            continue
        prov, up = text.split("|", 1)
        if prov.strip() and up.strip():
            pairs.add((prov.strip(), up.strip()))
    return pairs


def clear_retired_model_for_recovery(
    state: dict[str, Any], *, provider: str, upstream_model: str
) -> bool:
    """Explicitly authorize a reappeared retired model for exploration recovery probing."""
    clean_prov, clean_up = provider.strip(), upstream_model.strip()
    if not clean_prov or not clean_up:
        return False
    key = degraded_cooldown_key(clean_prov, clean_up)
    existing = _parse_cleared_retired(list(state.get("cleared_retired_models") or ()))
    if key in existing:
        return False
    existing.append(key)
    state["cleared_retired_models"] = sorted(existing)
    return True


def revoke_retired_clearance(state: dict[str, Any], *, provider: str, upstream_model: str) -> bool:
    """Remove a retired model from explicit recovery clearance after a failing probe."""
    key = degraded_cooldown_key(provider, upstream_model)
    existing = _parse_cleared_retired(list(state.get("cleared_retired_models") or ()))
    if key not in existing:
        return False
    state["cleared_retired_models"] = [item for item in existing if item != key]
    return True


DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS = 2048

_SPLIT_PART_COUNT = 3

_SPLIT_PERCENT_TOTAL = 100


def parse_capacity_split(raw: str | None, default_split: str = "80/15/5") -> tuple[int, int, int]:
    """Parse an ``established/explore/recovery`` percentage triple summing to 100."""
    text = (raw or default_split).strip()
    parts = [p.strip() for p in text.split("/")]
    if len(parts) != _SPLIT_PART_COUNT or not all(p.isdigit() for p in parts):
        raise ValueError(f"explore split {raw!r} must use 'E/X/R' integers summing to 100")
    est, exp, rec = (int(p) for p in parts)
    if est + exp + rec != _SPLIT_PERCENT_TOTAL:
        raise ValueError(f"explore split {raw!r} percentages must sum to 100")
    return est, exp, rec


def extract_exploration_variant_pairs(
    exploration_plan: Mapping[str, Any] | None,
) -> set[tuple[str, str]]:
    """Return ``{(slot_id, upstream_model)}`` pairs scheduled by ``--explore-discovered``."""
    if not isinstance(exploration_plan, Mapping):
        return set()
    return {
        (str(item["slot_id"]), str(item["upstream_model"]))
        for key in ("explore_variants", "recovery_variants")
        for item in exploration_plan.get(key) or ()
        if isinstance(item, Mapping)
    }


def _row_cooldown_remaining(row: Any, now: float) -> float:
    if not isinstance(row, Mapping):
        return 0.0
    cool = row.get("cooldown_until", 0)
    reset = row.get("header_reset_until", 0)
    cool_f = float(cool) if isinstance(cool, int | float) and not isinstance(cool, bool) else 0.0
    reset_f = (
        float(reset) if isinstance(reset, int | float) and not isinstance(reset, bool) else 0.0
    )
    return max(0.0, max(cool_f, reset_f) - now)


def _rewrite_secret(secret_ref: str | None, backend: str | None) -> str | None:
    if not secret_ref or not backend:
        return secret_ref
    try:
        parsed = parse_secret_ref(secret_ref)
    except ValueError:
        return secret_ref
    return f"secret://{backend}/{parsed.scope}/{parsed.key_name}"


def _prefix_max_cooldown(rows: Mapping[str, Any], prefix: str, now: float) -> float:
    best = 0.0
    for key, row in rows.items():
        if str(key).startswith(prefix):
            best = max(best, _row_cooldown_remaining(row, now))
    return best


def _slot_max_cooldown_seconds(  # noqa: PLR0913
    model: Mapping[str, Any],
    *,
    buckets: Mapping[str, Any],
    pools: Mapping[str, Any],
    faults: Mapping[str, Any],
    now: float,
    resolved_backend: str | None,
    governor: Any,
    quota_engine: Any = None,
) -> float:
    slot_id = str(model.get("model_id") or "").strip()
    prov = str(model.get("provider") or "").strip()
    ep = str(model.get("endpoint_url") or "").strip() or None
    raw_sec = str(model.get("secret_ref") or "").strip() or None
    alt_sec = _rewrite_secret(raw_sec, resolved_backend)
    bk_explicit = str(model.get("quota_bucket_key") or "").strip() or None
    pk_explicit = str(model.get("quota_pool_key") or "").strip() or None
    use_shared_pool = bool(pk_explicit) or provider_has_account_wide_windows(prov)
    best = 0.0
    for sec in dict.fromkeys((raw_sec, alt_sec)):
        bkey = derive_bucket_key(
            provider=prov, endpoint_url=ep, secret_ref=sec, quota_bucket_key=bk_explicit
        )
        best = max(
            best,
            _row_cooldown_remaining(buckets.get(bkey), now),
            _row_cooldown_remaining(faults.get(slot_fault_key(bkey, slot_id)), now),
        )
        if use_shared_pool:
            pkey = derive_pool_key(
                provider=prov, endpoint_url=ep, secret_ref=sec, quota_pool_key=pk_explicit
            )
            best = max(best, _row_cooldown_remaining(pools.get(pkey), now))
    host = endpoint_host(ep)
    prov_tok = safe_bucket_token(prov or "unspecified")
    if use_shared_pool:
        best = max(best, _prefix_max_cooldown(pools, f"pool|{prov_tok}|{host}|", now))
    if not bk_explicit and use_shared_pool:
        best = max(best, _prefix_max_cooldown(buckets, f"{prov_tok}|{host}|", now))
    if governor is not None:
        rem, _k, _sc = peek_slot_cooldown_detail(
            model, governor=governor, secret_ref_override=alt_sec
        )
        best = max(best, float(rem))
    active_engine = quota_engine if quota_engine is not None else shared_quota_engine()
    e_rem, _ek, _esc = engine_slot_cooldown_detail(model, engine=active_engine, now=now)
    best = max(best, float(e_rem))
    return best


def _mapping_section(state: Mapping[str, Any] | None, key: str) -> Mapping[str, Any]:
    raw = state.get(key) if isinstance(state, Mapping) else None
    return raw if isinstance(raw, Mapping) else {}


def _model_rows(models: Sequence[Mapping[str, Any]] | None) -> list[tuple[str, Mapping[str, Any]]]:
    if not isinstance(models, Sequence) or isinstance(models, str | bytes):
        return []
    return [
        (slot_id, model)
        for model in models
        if isinstance(model, Mapping) and (slot_id := str(model.get("model_id") or "").strip())
    ]


def long_cooling_slot_ids(  # noqa: PLR0913
    state: Mapping[str, Any] | None,
    models: Sequence[Mapping[str, Any]] | None,
    now: float,
    *,
    skip_threshold_seconds: float | None = None,
    resolved_backends: Mapping[str, str] | None = None,
    governor: Any = None,
    quota_engine: Any = None,
) -> set[str]:
    """Return slots whose bucket, pool, or slot cooldown exceeds ``sweep_cooldown_skip_seconds``."""
    threshold = (
        resolve_sweep_cooldown_skip_seconds()
        if skip_threshold_seconds is None
        else max(0.0, float(skip_threshold_seconds))
    )
    b_map = _mapping_section(state, "buckets")
    p_map = _mapping_section(state, "pools")
    f_map = _mapping_section(state, "slot_cooldowns")
    backends = resolved_backends or {}
    return {
        slot_id
        for slot_id, model in _model_rows(models)
        if _slot_max_cooldown_seconds(
            model,
            buckets=b_map,
            pools=p_map,
            faults=f_map,
            now=now,
            resolved_backend=backends.get(slot_id),
            governor=governor,
            quota_engine=quota_engine,
        )
        > threshold
    }


def provider_models_from_cache(cache_doc: Mapping[str, Any]) -> dict[str, list[str]]:
    """Extract deduplicated reachable upstream model lists grouped by provider."""
    providers = cache_doc.get("providers")
    if not isinstance(providers, Mapping):
        return {}
    grouped: dict[str, list[str]] = {}
    for raw_key, entry in sorted(providers.items()):
        if not isinstance(entry, Mapping) or not entry.get("reachable"):
            continue
        prov = str(entry.get("provider") or "").strip() or str(raw_key).split("|", 1)[0].strip()
        models = entry.get("discovered_models")
        if prov and isinstance(models, list):
            bucket = grouped.setdefault(prov, [])
            for item in models:
                mid = str(item).strip()
                if mid and mid not in bucket:
                    bucket.append(mid)
    return grouped


_HTTP_NOT_FOUND = 404


def _model_provider_maps(models_catalog: Any) -> tuple[dict[str, str], dict[str, str]]:
    raw_models = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (list(models_catalog) if isinstance(models_catalog, Sequence) else [])
    )
    prov_by_slot: dict[str, str] = {}
    up_by_slot: dict[str, str] = {}
    for entry in raw_models:
        if isinstance(entry, Mapping) and (mid := str(entry.get("model_id") or "").strip()):
            prov_by_slot[mid] = str(entry.get("provider") or "").strip()
            up_by_slot[mid] = str(entry.get("upstream_model") or "").strip()
    return prov_by_slot, up_by_slot


def _sync_single_run_cooldown(
    run: Mapping[str, Any],
    state: dict[str, Any],
    prov_by_slot: Mapping[str, str],
    up_by_slot: Mapping[str, str],
    now: float | None,
) -> tuple[bool, dict[str, str] | None]:
    if run.get("fault_owner") == "checker" or run.get("checker_infra"):
        return False, None
    base_slot = str(run.get("base_slot_id") or run.get("slot_id") or "").strip()
    prov = prov_by_slot.get(base_slot, "")
    up = str(
        run.get("upstream_model_override")
        or run.get("upstream_model")
        or up_by_slot.get(base_slot, "")
    ).strip()
    if not prov or not up:
        return False, None
    fc = str(run.get("fault_class") or "").strip().upper()
    reason_slug = str(run.get("failure_reason") or "").strip()
    err_text = str(run.get("last_error_reason") or reason_slug or "")
    is_modality_err = (
        fc == "SKIPPED_BY_MODALITY"
        or reason_slug == "skipped_by_modality"
        or is_non_chat_endpoint_error(err_text)
    )
    if is_modality_err or fc == "UPSTREAM_ACCESS_GATE" or reason_slug == "access_gated":
        eff_fc = "SKIPPED_BY_MODALITY" if is_modality_err else "UPSTREAM_ACCESS_GATE"
        ok = record_runtime_exclusion(
            state, provider=prov, upstream_model=up, reason=err_text, fault_class=eff_fc, now=now
        )
        return (
            (True, {"provider": prov, "upstream_model": up, "fault_class": eff_fc})
            if ok
            else (False, None)
        )
    is_missing_404 = (
        bool(run.get("dead_model"))
        or reason_slug in {"http_404", "http_404_not_found"}
        or run.get("last_http_status") == _HTTP_NOT_FOUND
    ) and fc not in INTERNAL_FAULT_CLASSES
    if fc in {"UPSTREAM_PROVIDER_FAULT", "UPSTREAM_MODEL_DEPRECATED"} or is_missing_404:
        eff_fc = fc or "UPSTREAM_MODEL_DEPRECATED"
        revoked = revoke_retired_clearance(state, provider=prov, upstream_model=up)
        recorded = record_degraded_cooldown(
            state, provider=prov, upstream_model=up, reason=err_text, fault_class=eff_fc, now=now
        )
        if recorded or revoked:
            return True, {"provider": prov, "upstream_model": up, "fault_class": eff_fc}
    elif str(run.get("status") or "") == "ok" and clear_degraded_cooldown(
        state, provider=prov, upstream_model=up
    ):
        return True, None
    return False, None


def sync_degraded_cooldowns_from_runs(
    runs: Sequence[Mapping[str, Any]],
    *,
    models_catalog: Any,
    explore_state_path: Path | str | None = None,
    workspace_root: Path | None = None,
    now: float | None = None,
) -> list[dict[str, str]]:
    """Persist runtime exclusions and 24h degraded cooldowns, clearing recovered models."""

    path = resolve_explore_state_path(explore_state_path, workspace_root=workspace_root)
    if path is None:
        return []
    prov_by_slot, up_by_slot = _model_provider_maps(models_catalog)
    state = load_explore_state(path)
    changed = False
    recorded: list[dict[str, str]] = []
    for run in runs:
        did_change, rec = _sync_single_run_cooldown(run, state, prov_by_slot, up_by_slot, now)
        changed = changed or did_change
        if rec is not None:
            recorded.append(rec)
    if changed:
        save_explore_state(path, state)
    return recorded


__all__ = [
    "DEFAULT_EXPLORE_MAX_OUTPUT_TOKENS",
    "DEFAULT_EXPLORE_STATE_PATH",
    "DEGRADED_COOLDOWN_SECONDS",
    "EXPLORE_ROTATION_STATE_ENV",
    "EXPLORE_STATE_ENV",
    "active_degraded_cooldown_keys",
    "active_runtime_exclusion_keys",
    "clear_degraded_cooldown",
    "clear_retired_model_for_recovery",
    "cleared_retired_keys",
    "degraded_cooldown_key",
    "extract_exploration_variant_pairs",
    "load_explore_state",
    "load_non_chat_modality_patterns",
    "load_non_chat_model_patterns",
    "long_cooling_slot_ids",
    "normalize_legacy_non_chat_patterns",
    "normalize_modality_patterns",
    "parse_capacity_split",
    "provider_models_from_cache",
    "record_degraded_cooldown",
    "record_runtime_exclusion",
    "resolve_explore_state_path",
    "revoke_retired_clearance",
    "save_explore_state",
    "sync_degraded_cooldowns_from_runs",
]
