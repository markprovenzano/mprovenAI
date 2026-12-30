"""Per-model sweep outage aggregation and automatic bounded due-watchlist probing."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver
from adapters.onboarding_parts.model_watchlist import (
    OutageWatchlistPolicy,
    graduate_watchlist_model,
    is_local_secret_error,
    is_non_chat_watchlist_model,
    load_model_watchlist,
    load_outage_watchlist_policy,
    prune_non_chat_watchlist_entries,
    record_watchlist_outage,
    resolve_model_watchlist_path,
    save_model_watchlist,
)
from adapters.transport import HttpTransportCallable

_INTERNAL_FAULT_CLASSES: frozenset[str] = frozenset(
    {"INTERNAL_PARAM", "INTERNAL_ROUTING", "INTERNAL_ADAPTER"}
)
_EXEMPT_FAULT_CLASSES: frozenset[str] = frozenset(
    {
        "SKIPPED_POOL_COOLING",
        "SKIPPED_SLOT_TIMEOUT_COOLING",
        "UPSTREAM_ACCESS_GATE",
        "SKIPPED_BY_MODALITY",
    }
)
_EXEMPT_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "rate_limit_exceeded",
        "billing_required",
        "skipped_pool_cooling",
        "skipped_slot_timeout_cooling",
        "access_gated",
        "skipped_by_modality",
        "missing_secret",
        "secret_unavailable",
    }
)


def is_outage_run(run: Mapping[str, Any], policy: OutageWatchlistPolicy | None = None) -> bool:
    """Return True when a drafter run reflects an upstream outage for watchlist tracking."""
    if run.get("fault_owner") == "checker" or run.get("checker_infra"):
        return False
    pol = policy or load_outage_watchlist_policy()
    fc = str(run.get("fault_class") or "").strip().upper()
    if fc in _INTERNAL_FAULT_CLASSES or fc in _EXEMPT_FAULT_CLASSES:
        return False
    reason = str(run.get("failure_reason") or "").strip().lower()
    err_detail = str(run.get("last_error_reason") or "").strip()
    if reason in _EXEMPT_FAILURE_REASONS or is_local_secret_error(reason, err_detail):
        return False
    up_model = str(run.get("upstream_model_override") or run.get("upstream_model") or "").strip()
    if up_model and is_non_chat_watchlist_model(up_model):
        return False
    if err_detail:
        from adapters.model_check_parts.fault_classification import (  # noqa: PLC0415
            is_non_chat_endpoint_error,
        )

        if is_non_chat_endpoint_error(err_detail):
            return False
    code = run.get("last_http_status")
    has_code = (
        isinstance(code, int) and not isinstance(code, bool) and code in pol.outage_status_codes
    )
    return bool(
        has_code
        or bool(run.get("job_timed_out"))
        or bool(run.get("dead_model"))
        or reason in pol.outage_failure_reasons
        or fc in pol.outage_fault_classes
    )


def _slot_maps(models_catalog: Any) -> tuple[dict[str, str], dict[str, str]]:
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (list(models_catalog) if isinstance(models_catalog, Sequence) else [])
    )
    prov_map: dict[str, str] = {}
    up_map: dict[str, str] = {}
    for entry in raw:
        if isinstance(entry, Mapping) and (mid := str(entry.get("model_id") or "").strip()):
            prov_map[mid] = str(entry.get("provider") or "").strip()
            up_map[mid] = str(entry.get("upstream_model") or "").strip()
    return prov_map, up_map


def _outage_signal_rank(run: Mapping[str, Any], pol: OutageWatchlistPolicy) -> int:
    code = run.get("last_http_status")
    if isinstance(code, int) and not isinstance(code, bool) and code in pol.outage_status_codes:
        return 0
    if bool(run.get("dead_model")):
        return 1
    fc = str(run.get("fault_class") or "").strip().upper()
    if fc in pol.outage_fault_classes:
        return 2
    return 3


def _group_runs_by_model(
    runs: Sequence[Mapping[str, Any]],
    prov_map: Mapping[str, str],
    up_map: Mapping[str, str],
) -> dict[tuple[str, str], dict[str, Any]]:
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for run in runs:
        base_slot = str(run.get("base_slot_id") or run.get("slot_id") or "").strip()
        prov = prov_map.get(base_slot, "")
        up = str(
            run.get("upstream_model_override")
            or run.get("upstream_model")
            or up_map.get(base_slot, "")
        ).strip()
        if not prov or not up:
            continue
        key = (prov.lower(), up.lower())
        bucket = grouped.setdefault(
            key, {"provider": prov, "upstream_model": up, "slot_id": base_slot, "runs": []}
        )
        bucket["runs"].append(run)
    return grouped


def _sync_model_bucket(
    bucket: Mapping[str, Any],
    state: dict[str, Any],
    pol: OutageWatchlistPolicy,
    now: float | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    prov, up, slot_id = bucket["provider"], bucket["upstream_model"], bucket["slot_id"]
    model_runs: list[Mapping[str, Any]] = bucket["runs"]
    has_ok = any(
        str(r.get("status") or "").strip() == "ok" and not r.get("checker_infra")
        for r in model_runs
    )
    if has_ok:
        return None, graduate_watchlist_model(state, provider=prov, upstream_model=up, now=now)
    outage_runs = [r for r in model_runs if is_outage_run(r, pol)]
    if not outage_runs:
        return None, None
    outage_runs.sort(key=lambda r: _outage_signal_rank(r, pol))
    rep = outage_runs[0]
    rec = record_watchlist_outage(
        state,
        provider=prov,
        upstream_model=up,
        slot_id=slot_id,
        status_code=rep.get("last_http_status"),
        failure_reason=str(rep.get("failure_reason") or ""),
        fault_class=str(rep.get("fault_class") or ""),
        detail=str(rep.get("last_error_reason") or ""),
        now=now,
        policy=pol,
    )
    return rec, None


def sync_watchlist_from_runs(  # noqa: PLR0913
    runs: Sequence[Mapping[str, Any]],
    *,
    models_catalog: Any,
    watchlist_path: Path | str | None = None,
    workspace_root: Path | None = None,
    now: float | None = None,
    policy: OutageWatchlistPolicy | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Aggregate runs per ``(provider, upstream_model)`` before mutating watchlist state."""
    path = resolve_model_watchlist_path(watchlist_path, workspace_root=workspace_root)
    if path is None:
        return {"recorded": [], "graduated": []}
    pol = policy or load_outage_watchlist_policy()
    prov_map, up_map = _slot_maps(models_catalog)
    state = load_model_watchlist(path)
    pruned = prune_non_chat_watchlist_entries(state)
    recorded: list[dict[str, Any]] = []
    graduated: list[dict[str, Any]] = []
    for _key, bucket in sorted(_group_runs_by_model(runs, prov_map, up_map).items()):
        rec, grad = _sync_model_bucket(bucket, state, pol, now)
        if rec is not None:
            recorded.append(rec)
        if grad is not None:
            graduated.append(grad)
    if recorded or graduated or pruned:
        save_model_watchlist(path, state)
    return {"recorded": recorded, "graduated": graduated}


def cooling_providers_from_quota(  # noqa: PLR0913
    models_catalog: Any,
    *,
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    quota_governor: Any = None,
    resolved_backends: Mapping[str, str] | None = None,
    now: float | None = None,
) -> set[str]:
    """Return lowercase provider names currently in active bucket/pool cooldown."""
    from adapters.eval_parts.exploration_cooling import long_cooling_slot_ids  # noqa: PLC0415
    from adapters.model_check_parts.routing_signals import load_live_quota_state  # noqa: PLC0415

    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else (list(models_catalog) if isinstance(models_catalog, Sequence) else [])
    )
    entries = [dict(e) for e in raw if isinstance(e, Mapping)]
    if not entries:
        return set()
    live_quota: Mapping[str, Any] = (
        quota_state
        if isinstance(quota_state, Mapping)
        else (load_live_quota_state(quota_state_path) or {})
    )
    moment = time.time() if now is None else float(now)
    cooled_slots = long_cooling_slot_ids(
        live_quota,
        entries,
        moment,
        resolved_backends=resolved_backends,
        governor=quota_governor,
    )
    return {
        str(e.get("provider") or "").strip().lower()
        for e in entries
        if str(e.get("model_id") or "").strip() in cooled_slots
        and str(e.get("provider") or "").strip()
    }


def run_due_watchlist_probes(  # noqa: PLR0913
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    watchlist_path: Path | str | None = None,
    workspace_root: Path | None = None,
    secret_resolver: SecretResolver | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    http_transport: HttpTransportCallable | None = None,
    quota_state: Mapping[str, Any] | None = None,
    quota_state_path: Path | None = None,
    quota_governor: Any = None,
    preferred_secret_backend: str | None = None,
    resolved_backends: Mapping[str, str] | None = None,
    now: float | None = None,
    policy: OutageWatchlistPolicy | None = None,
    environment: str = "local",
    max_probes: int | None = None,
) -> dict[str, Any] | None:
    """Load due watchlist entries, skip cooling providers, probe bounded count, and save."""
    from adapters.onboarding_parts.watchlist_probe import (  # noqa: PLC0415
        probe_due_watchlist_models,
    )

    path = resolve_model_watchlist_path(watchlist_path, workspace_root=workspace_root)
    if path is None:
        return None
    state = load_model_watchlist(path)
    if not state.get("entries"):
        return None
    before_keys = set(state.get("entries") or ())
    pol = policy or load_outage_watchlist_policy()
    limit = pol.watchlist_max_probes_per_sweep if max_probes is None else max(0, int(max_probes))
    cooling_provs = cooling_providers_from_quota(
        models_catalog,
        quota_state=quota_state,
        quota_state_path=quota_state_path,
        quota_governor=quota_governor,
        resolved_backends=resolved_backends,
        now=now,
    )
    result = probe_due_watchlist_models(
        state,
        models_catalog,
        secret_resolver=secret_resolver,
        secrets_catalog=secrets_catalog,
        http_transport=http_transport,
        preferred_secret_backend=preferred_secret_backend,
        resolved_backends=resolved_backends,
        now=now,
        policy=pol,
        environment=environment,
        max_probes=limit,
        cooling_providers=cooling_provs,
    )
    if result["probed_count"] > 0 or set(state.get("entries") or ()) != before_keys:
        save_model_watchlist(path, state)
    return result


def sync_and_probe_sweep_watchlist(
    runs: Sequence[Mapping[str, Any]],
    *,
    loaded_models: Any,
    ctx: Mapping[str, Any],
    discovery: Mapping[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any] | None]:
    """Run per-model outage aggregation followed by bounded automatic due-watchlist probing."""
    wl_path = ctx.get("watchlist_path")
    wl_sync = sync_watchlist_from_runs(runs, models_catalog=loaded_models, watchlist_path=wl_path)
    shared_kw = ctx.get("shared_loop_kwargs") or {}
    preferred = ctx.get("preferred_secret_backend") or shared_kw.get("preferred_secret_backend")
    backends = discovery.get("resolved_backends") or ctx.get("backends")
    probes = run_due_watchlist_probes(
        loaded_models,
        watchlist_path=wl_path,
        secret_resolver=shared_kw.get("secret_resolver"),
        secrets_catalog=shared_kw.get("secrets_catalog"),
        http_transport=shared_kw.get("http_transport"),
        quota_state=ctx.get("quota_state"),
        quota_state_path=ctx.get("quota_state_path"),
        quota_governor=ctx.get("quota_governor"),
        preferred_secret_backend=preferred,
        resolved_backends=backends,
    )
    active_probes = (
        probes
        if isinstance(probes, Mapping) and (probes["probed_count"] > 0 or probes["skipped"])
        else None
    )
    return wl_sync, active_probes


__all__ = [
    "cooling_providers_from_quota",
    "is_outage_run",
    "run_due_watchlist_probes",
    "sync_and_probe_sweep_watchlist",
    "sync_watchlist_from_runs",
]
