"""Variant parsing, scoreboard labeling, and paused-slot sweep helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib import parse as urllib_parse

from adapters.model_check_parts.feedback_routing import (
    DEFAULT_ROUTING_FEEDBACK_PATH,
    load_routing_feedback,
)
from adapters.model_check_parts.routing_signals import isolated_default_feedback_path
from adapters.onboarding_parts.slots import normalize_host_endpoint


def resolve_sweep_feedback(
    routing_feedback: Mapping[str, Any] | None,
    routing_feedback_path: Path | str | None,
) -> Mapping[str, Any] | None:
    """Resolve explicit or isolated default routing feedback for sweep discovery."""
    if isinstance(routing_feedback, Mapping):
        return routing_feedback
    if routing_feedback_path is not None:
        return load_routing_feedback(routing_feedback_path)
    fb_path = isolated_default_feedback_path(DEFAULT_ROUTING_FEEDBACK_PATH)
    return load_routing_feedback(fb_path) if fb_path is not None else None


def attach_slot_upstream_models(
    summary: dict[str, Any], slot_upstreams: Mapping[str, str]
) -> dict[str, Any]:
    """Backfill ``upstream_model`` on ``summary['by_slot']`` entries from discovery metadata."""
    by_slot = summary.get("by_slot")
    if isinstance(by_slot, dict):
        for sid, stats in by_slot.items():
            if (
                isinstance(stats, dict)
                and not stats.get("upstream_model")
                and (up := slot_upstreams.get(str(sid)))
            ):
                stats["upstream_model"] = up
    return summary


def _canonical_local_endpoint(raw: Any) -> str:
    """Normalize local loopback endpoints so ``localhost`` and ``127.0.0.1`` match identically."""
    norm = normalize_host_endpoint(str(raw)) if isinstance(raw, str) and raw.strip() else None
    if not norm:
        return ""
    parsed = urllib_parse.urlsplit(norm)
    host = "localhost" if (parsed.hostname or "").lower() == "127.0.0.1" else parsed.hostname or ""
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urllib_parse.urlunsplit((parsed.scheme.lower(), netloc, parsed.path.rstrip("/"), "", ""))


def _catalog_index(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return {}
    return {
        str(entry["model_id"]).strip(): entry
        for entry in raw
        if isinstance(entry, Mapping) and str(entry.get("model_id") or "").strip()
    }


def deduplicate_local_slots(
    local_slots: Sequence[str],
    *,
    resolved_endpoints: Mapping[str, str],
    resolved_models: Mapping[str, str],
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    preferred_slot_id: str = "local_gpu_default",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Deduplicate local slots resolving to identical ``(endpoint_url, upstream_model)`` pairs."""
    by_id = _catalog_index(models_catalog)
    groups: dict[tuple[str, str], list[str]] = {}
    raw_meta: dict[str, tuple[str, str]] = {}
    for sid in local_slots:
        entry = by_id.get(sid, {})
        ep = str(resolved_endpoints.get(sid) or entry.get("endpoint_url") or "").strip()
        mod = str(resolved_models.get(sid) or entry.get("upstream_model") or "").strip()
        raw_meta[sid] = (ep, mod)
        norm_ep = _canonical_local_endpoint(ep)
        key = (norm_ep, mod.lower()) if norm_ep else (f"__slot__:{sid}", "")
        groups.setdefault(key, []).append(sid)
    kept_set: set[str] = set()
    skipped: list[dict[str, Any]] = []
    for members in groups.values():
        keeper = preferred_slot_id if preferred_slot_id in members else members[0]
        kept_set.add(keeper)
        for sid in members:
            if sid != keeper:
                ep, mod = raw_meta[sid]
                skipped.append(
                    {
                        "slot_id": sid,
                        "kept_slot_id": keeper,
                        "endpoint_url": ep,
                        "upstream_model": mod or None,
                        "reason": "duplicate_local_endpoint_model",
                    }
                )
    return [sid for sid in local_slots if sid in kept_set], skipped


def slot_upstream_map(
    doctor: Mapping[str, Any],
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """Build ``{slot_id: upstream_model}`` from doctor diagnostics and catalog defaults."""
    resolved: dict[str, str] = {}
    for sid, entry in _catalog_index(models_catalog).items():
        raw_up = entry.get("upstream_model")
        if isinstance(raw_up, str) and raw_up.strip():
            resolved[sid] = raw_up.strip()
    diags = doctor.get("slot_diagnostics")
    if isinstance(diags, Sequence) and not isinstance(diags, str | bytes):
        for item in diags:
            if isinstance(item, Mapping):
                mid = str(item.get("model_id") or "").strip()
                up = str(item.get("upstream_model") or "").strip()
                if mid and up:
                    resolved[mid] = up
    for sid, up in (doctor.get("resolved_local_models") or {}).items():
        if str(sid).strip() and str(up).strip():
            resolved[str(sid).strip()] = str(up).strip()
    return resolved


def parse_variant_specs(raw_variants: Sequence[str]) -> list[tuple[str, str]]:
    """Parse repeatable ``SLOT_ID=UPSTREAM_MODEL`` flags into deduplicated pairs."""
    specs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_variants:
        text = str(item).strip()
        if "=" not in text:
            raise ValueError(f"variant {item!r} must follow SLOT_ID=UPSTREAM_MODEL format")
        slot_id, upstream = (part.strip() for part in text.split("=", maxsplit=1))
        if not slot_id or not upstream:
            raise ValueError(f"variant {item!r} requires non-blank slot_id and upstream_model")
        pair = (slot_id, upstream)
        if pair not in seen:
            seen.add(pair)
            specs.append(pair)
    return specs


def format_variant_label(slot_id: str, upstream_model: str | None) -> str:
    """Format scoreboard row label ``slot_id[upstream_model]`` when overridden."""
    clean_slot = slot_id.strip()
    clean_up = upstream_model.strip() if isinstance(upstream_model, str) else ""
    return f"{clean_slot}[{clean_up}]" if clean_up else clean_slot


def paused_slot_ids(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> set[str]:
    """Return all cataloged ``model_id`` entries marked ``status='paused'``."""
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return set()
    return {
        str(entry["model_id"]).strip()
        for entry in raw
        if isinstance(entry, Mapping)
        and str(entry.get("model_id") or "").strip()
        and str(entry.get("status", "")).strip() == "paused"
    }


def unpause_explicit_for_probe(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    allowed_ids: set[str],
) -> Mapping[str, Any] | Sequence[Mapping[str, Any]]:
    """Return an in-memory copy with explicitly requested paused slots probeable."""
    raw = (
        models_catalog.get("models", []) if isinstance(models_catalog, Mapping) else models_catalog
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return models_catalog
    copied = [
        {**entry, "status": "planned"}
        if isinstance(entry, Mapping)
        and str(entry.get("status", "")).strip() == "paused"
        and str(entry.get("model_id", "")).strip() in allowed_ids
        else entry
        for entry in raw
    ]
    return {**models_catalog, "models": copied} if isinstance(models_catalog, Mapping) else copied


def exclude_paused_defaults(
    slots: list[str], paused_ids: set[str], explicit_union: Sequence[str]
) -> list[str]:
    """Filter paused slots from default sweeps unless explicitly requested."""
    if explicit_union or not paused_ids:
        return slots
    return [slot_id for slot_id in slots if slot_id not in paused_ids]


def resolve_selected_labels(
    discovery: Mapping[str, Any], variant_specs: Sequence[tuple[str, str]]
) -> list[str]:
    """Build display slot labels across explicit base slots and variant overrides."""
    if not variant_specs:
        return list(discovery["selected_slots"])
    ready_set = set(discovery["all_ready_slots"])
    return [
        *discovery["explicit_base_slots"],
        *(
            format_variant_label(slot_id, up)
            for slot_id, up in variant_specs
            if slot_id in ready_set
        ),
    ]


def build_sweep_execution_context(  # noqa: PLR0913
    *,
    discovery: Mapping[str, Any],
    loaded_models: Any,
    loaded_secrets: Any,
    routers_catalog: Any,
    model_capabilities: Any,
    onboarding_profiles: Any,
    preferred_secret_backend: str | None,
    gate_loop_runner: Any,
    safe_log: str | None,
    catalogs_dir: Any,
    active_tracker: Any,
    rotate_checker: bool,
    checker_slot_id: str | None,
    harness_id: str,
    secret_resolver: Any,
    env_getter: Any,
    http_transport: Any,
    probe_transport: Any,
    explore_variant_pairs: set[tuple[str, str]] | None = None,
    job_timeout_seconds: float | None = None,
    custom_gate_loop_runner: bool = False,
    dataset_revision: str = "",
    panel_provider_diversity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the shared execution context dictionary consumed by scheduled eval sweep jobs."""
    return {
        "local_slot_set": set(discovery["all_ready_local_slots"]),
        "models_catalog": loaded_models,
        "backends": discovery["resolved_secret_backends"],
        "preferred_secret_backend": preferred_secret_backend,
        "gate_loop_runner": gate_loop_runner,
        "custom_gate_loop_runner": bool(custom_gate_loop_runner),
        "dataset_revision": str(dataset_revision or ""),
        "panel_provider_diversity": (
            dict(panel_provider_diversity)
            if isinstance(panel_provider_diversity, Mapping)
            else None
        ),
        "trajectory_log_path": safe_log,
        "catalogs_dir": catalogs_dir,
        "discovery": discovery,
        "budget_tracker": active_tracker,
        "job_timeout_seconds": job_timeout_seconds,
        "resolved_local_models": dict(discovery.get("resolved_local_models") or {}),
        "resolved_local_endpoints": dict(discovery.get("resolved_local_endpoints") or {}),
        "slot_upstream_models": dict(discovery.get("slot_upstream_models") or {}),
        "explore_variant_pairs": set(explore_variant_pairs or ()),
        "rotate_checker": bool(rotate_checker) and not (checker_slot_id or "").strip(),
        "shared_loop_kwargs": {
            "harness_id": harness_id,
            "usage_snapshot": discovery["usage_snapshot"],
            "models_catalog": loaded_models,
            "routers_catalog": routers_catalog,
            "secrets_catalog": loaded_secrets,
            "model_capabilities": model_capabilities,
            "onboarding_profiles": onboarding_profiles,
            "secret_resolver": secret_resolver,
            "preferred_secret_backend": preferred_secret_backend,
            "env_getter": env_getter,
            "http_transport": http_transport,
            "probe_transport": probe_transport,
        },
    }


def build_discovery_result(  # noqa: PLR0913
    *,
    clean_scope: str,
    scoped_local: list[str],
    scoped_cloud: list[str],
    selected: list[str],
    explicit_clean: list[str],
    skipped: list[str],
    skipped_duplicates: list[dict[str, Any]],
    paused_ids: set[str],
    quarantined_ids: set[str],
    resolved_local_models: dict[str, str],
    resolved_local_endpoints: dict[str, str],
    loaded_models: Any,
    doctor: Mapping[str, Any],
    all_local: list[str],
    all_cloud: list[str],
    backends: dict[str, str],
    paused_from_doctor: Sequence[str],
) -> dict[str, Any]:
    """Assemble the standardized ``discover_sweep_slots`` result dictionary."""
    usage = doctor.get("usage_snapshot")
    return {
        "scope": clean_scope,
        "local_slots": scoped_local,
        "cloud_slots": scoped_cloud,
        "selected_slots": selected,
        "explicit_base_slots": [s for s in explicit_clean if s in set(selected)],
        "skipped_slots": skipped,
        "skipped_duplicate_aliases": skipped_duplicates,
        "paused_slots": sorted(paused_ids | set(paused_from_doctor)),
        "quarantined_slots": sorted(quarantined_ids),
        "resolved_local_models": resolved_local_models,
        "resolved_local_endpoints": resolved_local_endpoints,
        "slot_upstream_models": slot_upstream_map(doctor, loaded_models),
        "all_ready_local_slots": all_local,
        "all_ready_cloud_slots": all_cloud,
        "all_ready_slots": [*all_local, *all_cloud],
        "resolved_secret_backends": backends,
        "usage_snapshot": dict(usage) if isinstance(usage, Mapping) else None,
        "doctor_status": str(doctor.get("status") or "unknown"),
        "catalogs_mutated": False,
    }
