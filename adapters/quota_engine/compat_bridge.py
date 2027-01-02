"""Compatibility bridge wiring UnifiedQuotaEngine into legacy quota, admission, and scoring."""

from __future__ import annotations

import argparse
import json
import re
import threading
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.quota_engine.catalog import ProviderQuotasCatalog, load_provider_quotas_catalog
from adapters.quota_engine.classifier_rules import (
    clamp_request_max_tokens as clamp_outbound_max_tokens,
)
from adapters.quota_engine.drain.brief import (
    add_drain_parser,
    compute_scarcity_signal,
    format_drain_plan,
)
from adapters.quota_engine.engine import UnifiedQuotaEngine
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_MODELS_CATALOG_PATH = Path("catalogs/models.json")


class _SharedEngineHolder:
    engine: UnifiedQuotaEngine | None = None
    catalog_cache: ProviderQuotasCatalog | None = None
    lock = threading.RLock()


def shared_quota_engine() -> UnifiedQuotaEngine:
    """Return the process-wide ``UnifiedQuotaEngine`` (isolated to memory under unittest)."""
    with _SharedEngineHolder.lock:
        if _SharedEngineHolder.engine is None:
            _SharedEngineHolder.engine = UnifiedQuotaEngine(
                catalog=cached_provider_quotas_catalog()
            )
        return _SharedEngineHolder.engine


def reset_shared_quota_engine(engine: UnifiedQuotaEngine | None = None) -> None:
    """Replace or reset the process-wide ``UnifiedQuotaEngine`` instance."""
    with _SharedEngineHolder.lock:
        if _SharedEngineHolder.engine is not None and _SharedEngineHolder.engine is not engine:
            _SharedEngineHolder.engine.store.close()
        _SharedEngineHolder.engine = engine


def cached_provider_quotas_catalog() -> ProviderQuotasCatalog:
    """Return the cached declarative ``ProviderQuotasCatalog`` loaded from disk."""
    with _SharedEngineHolder.lock:
        if _SharedEngineHolder.catalog_cache is None:
            _SharedEngineHolder.catalog_cache = load_provider_quotas_catalog()
        return _SharedEngineHolder.catalog_cache


def is_provider_per_model(
    provider: str | None, *, catalog: ProviderQuotasCatalog | None = None
) -> bool:
    """Return True when ``provider`` is declared ``per_model`` or ``unlimited`` in catalog."""
    spec = (catalog or cached_provider_quotas_catalog()).get_provider(provider)
    return spec is not None and spec.limit_scope in {"per_model", "unlimited"}


def provider_has_account_wide_windows(
    provider: str | None, *, catalog: ProviderQuotasCatalog | None = None
) -> bool:
    """Return True when ``provider`` enforces shared account-wide quota windows."""
    spec = (catalog or cached_provider_quotas_catalog()).get_provider(provider)
    return spec is None or (
        spec.limit_scope in {"account_wide", "hybrid"} and bool(spec.account_windows)
    )


def engine_slot_cooldown_detail(  # noqa: PLR0913
    slot: Mapping[str, Any],
    *,
    upstream_model: str | None = None,
    engine: UnifiedQuotaEngine | None = None,
    stakes: str = "standard",
    now: datetime | float | int | None = None,
) -> tuple[float, str, str]:
    """Return ``(remaining_seconds, cooling_key, scope)`` from ``UnifiedQuotaEngine``."""
    active = engine or shared_quota_engine()
    decision = active.check_admission(slot, upstream_model=upstream_model, stakes=stakes, now=now)
    if decision.admitted:
        return 0.0, "", ""
    key = f"{decision.provider}:{decision.upstream_model}:{decision.blocking_window or 'quota'}"
    scope = "account" if decision.blocking_scope == "account" else "model"
    wait_s = max(0.0, float(decision.retry_after_seconds))
    if decision.tier_unavailable and wait_s <= 0.0:
        wait_s = 86400.0
    return wait_s, key, scope


def engine_slot_headroom_and_signal(  # noqa: PLR0913
    slot: Mapping[str, Any],
    *,
    upstream_model: str | None = None,
    engine: UnifiedQuotaEngine | None = None,
    stakes: str = "standard",
    now: datetime | float | int | None = None,
) -> tuple[float, float]:
    """Return ``(headroom_override_or_1, scarcity_utilization_multiplier)`` for scoring."""
    active = engine or shared_quota_engine()
    decision = active.check_admission(slot, upstream_model=upstream_model, stakes=stakes, now=now)
    if not decision.admitted:
        return 0.0, 0.0
    sig = active.scarcity_and_utilization_signal(
        slot, upstream_model=upstream_model, stakes=stakes, now=now
    )
    return float(sig.get("remaining_ratio", 1.0)), float(sig.get("effective_multiplier", 1.0))


def _is_local_slot(slot: Mapping[str, Any] | str) -> bool:
    if not isinstance(slot, Mapping):
        return str(slot or "").strip().lower() == "local_gpu"
    return (
        canonical_provider_key(
            str(slot.get("provider") or ""),
            slot_id=str(slot.get("model_id") or "") or None,
            endpoint_url=str(slot.get("endpoint_url") or "") or None,
        )
        == "local_gpu"
    )


def sync_exchange_to_engine(  # noqa: PLR0913
    slot: Mapping[str, Any] | str,
    *,
    upstream_model: str | None = None,
    lease_id: str | None = None,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
    error_body: str | None = None,
    total_tokens: int = 0,
    completion_tokens: int = 0,
    succeeded: bool = True,
    engine: UnifiedQuotaEngine | None = None,
) -> dict[str, Any] | None:
    """Mirror a completed cloud HTTP exchange into ``UnifiedQuotaEngine``."""
    if _is_local_slot(slot):
        return None
    return (engine or shared_quota_engine()).record_call_result(
        slot,
        upstream_model=upstream_model,
        lease_id=lease_id,
        status_code=status_code,
        headers=headers,
        error_body=error_body,
        total_tokens=total_tokens,
        completion_tokens=completion_tokens,
        succeeded=succeeded,
    )


def _extract_request_int(usage: Mapping[str, Any], *keys: str) -> int:
    for k in keys:
        v = usage.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return 0


def extract_response_token_usage(raw_body: str | None) -> tuple[int, int]:
    """Extract ``(total_tokens, completion_tokens)`` from an HTTP JSON response body."""
    if not isinstance(raw_body, str) or "usage" not in raw_body:
        return 0, 0
    try:
        parsed = json.loads(raw_body)
    except (TypeError, ValueError):
        return 0, 0
    if not isinstance(parsed, Mapping):
        return 0, 0
    usage = parsed.get("usage")
    if not isinstance(usage, Mapping) and isinstance(res := parsed.get("result"), Mapping):
        usage = res.get("usage")
    if not isinstance(usage, Mapping):
        return 0, 0
    prompt = _extract_request_int(usage, "prompt_tokens", "input_tokens")
    completion = _extract_request_int(usage, "completion_tokens", "output_tokens")
    total = _extract_request_int(usage, "total_tokens") or (prompt + completion)
    return total, completion


def extract_response_total_tokens(raw_body: str | None) -> int:
    """Extract total token usage from an OpenAI or Cloudflare JSON response body."""
    return extract_response_token_usage(raw_body)[0]


def request_slot_payload(request: Any) -> dict[str, Any]:
    """Convert a ``ModelInvocationRequest`` into a slot mapping for quota engine calls."""
    return {
        "model_id": request.model_id,
        "provider": request.provider,
        "endpoint_url": request.endpoint_url,
        "upstream_model": request.effective_model_name,
    }


def sync_tokens_to_engine(
    slot: Mapping[str, Any] | str,
    tokens: int,
    *,
    completion_tokens: int = 0,
    upstream_model: str | None = None,
    engine: UnifiedQuotaEngine | None = None,
) -> None:
    """Account parsed token usage into ``UnifiedQuotaEngine`` without double-counting requests."""
    if (tokens <= 0 and completion_tokens <= 0) or _is_local_slot(slot):
        return
    from adapters.quota_engine.probes import resolve_slot_provider_and_model  # noqa: PLC0415

    active = engine or shared_quota_engine()
    resolved = active.catalog.resolve(*resolve_slot_provider_and_model(slot, upstream_model))
    active._increment_windows(  # noqa: SLF001
        resolved,
        count_req=False,
        tokens=max(0, int(tokens)),
        completion_tokens=max(0, int(completion_tokens)),
        current=active.now(),
    )


def handle_drain(args: argparse.Namespace, **overrides: Any) -> int:
    """Execute ``python -m adapters.cli drain`` with zero catalog mutation."""
    from adapters.quota_engine.drain.modes import build_default_drain_job_runner  # noqa: PLC0415
    from adapters.quota_engine.drain.planner import run_drain_session  # noqa: PLC0415

    models = overrides.pop("models_catalog", None)
    if models is None:
        loaded, _err = load_catalog_payload(DEFAULT_MODELS_CATALOG_PATH)
        models = loaded if isinstance(loaded, Mapping) else {"models": []}
    mode = str(getattr(args, "mode", "mixed") or "mixed")
    dry_run = bool(getattr(args, "dry_run", False))
    sec_backend = getattr(args, "secret_backend", None)
    eval_hook, work_hook = overrides.pop("eval_hook", None), overrides.pop("work_hook", None)
    active_runner = overrides.pop("job_runner", None) or (
        None
        if dry_run
        else build_default_drain_job_runner(
            mode=mode,
            models_catalog=models,
            preferred_secret_backend=sec_backend,
            no_prompt=bool(getattr(args, "no_prompt", False)),
            workspace_root=overrides.get("workspace_root"),
            eval_hook=eval_hook,
            work_hook=work_hook,
        )
    )
    inc_disc = overrides.pop(
        "include_discovered_candidates",
        not bool(getattr(args, "no_discovery", False)),
    )
    max_lanes = overrides.pop(
        "max_parallel_lanes",
        getattr(args, "max_parallel_lanes", None),
    )
    result = run_drain_session(
        overrides.pop("engine", None) or shared_quota_engine(),
        models,
        mode=mode,
        for_duration=getattr(args, "for_duration", None),
        until_clock=getattr(args, "until_clock", None),
        until_reset=bool(getattr(args, "until_reset", False)),
        wake_buffer_minutes=getattr(args, "wake_buffer_minutes", None),
        use_post_reset_budget=bool(getattr(args, "use_post_reset_budget", False)),
        ignore_proportional_pacing=bool(getattr(args, "ignore_proportional_pacing", False)),
        max_cost_usd=getattr(args, "max_cost_usd", None),
        dry_run=dry_run,
        job_runner=active_runner,
        max_parallel_lanes=max_lanes,
        include_discovered_candidates=inc_disc,
        preferred_secret_backend=sec_backend,
        **overrides,
    )
    print(
        json.dumps(result, indent=2, sort_keys=True)
        if getattr(args, "json_output", False)
        else format_drain_plan(result)
    )
    return 0


_SI_MULT: dict[str, float] = {"k": 1_000.0, "m": 1_000_000.0, "b": 1_000_000_000.0}
_NUM_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([kmb])?$", re.IGNORECASE)


def _parse_num(raw: str) -> int | None:
    tok = raw.strip().replace(",", "")
    if not tok or tok == "-" or tok.lower() in {"unlimited", "inf", "none", "n/a"}:
        return None
    if (m := _NUM_RE.fullmatch(tok)) is None:
        return None
    return int(round(float(m.group(1)) * _SI_MULT.get((m.group(2) or "").lower(), 1.0)))


def parse_quota_cell(cell: str | None) -> tuple[int | None, int | None]:
    """Parse AI Studio copy-paste strings (``'7 / 14.4K'``, ``'0 / Unlimited'``, ``'-'``)."""
    cleaned = str(cell or "").strip()
    if not cleaned or cleaned == "-":
        return None, None
    if "/" in cleaned:
        left, right = cleaned.split("/", maxsplit=1)
        return _parse_num(left), _parse_num(right)
    return None, _parse_num(cleaned)


__all__ = [
    "add_drain_parser",
    "cached_provider_quotas_catalog",
    "clamp_outbound_max_tokens",
    "compute_scarcity_signal",
    "engine_slot_cooldown_detail",
    "engine_slot_headroom_and_signal",
    "extract_response_token_usage",
    "extract_response_total_tokens",
    "handle_drain",
    "is_provider_per_model",
    "parse_quota_cell",
    "provider_has_account_wide_windows",
    "request_slot_payload",
    "reset_shared_quota_engine",
    "shared_quota_engine",
    "sync_exchange_to_engine",
    "sync_tokens_to_engine",
]
