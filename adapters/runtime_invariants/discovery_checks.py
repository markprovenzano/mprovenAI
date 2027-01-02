"""Behavioral runtime invariant (5) zero-cost discovery hygiene and catalog immutability."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.provider_cache import save_provider_models_cache
from adapters.quota_engine.clock_resets import to_iso_utc
from adapters.quota_engine.drain.planner import build_drain_plan, run_drain_session
from adapters.runtime_invariants.fixtures import make_memory_engine, synth_cloud_slot


def _seed_blocked_window(store: Any, now: datetime, reset_at: datetime) -> None:
    store.upsert_window(
        {
            "provider": "synth_blocked",
            "scope_type": "model",
            "scope_key": "synth-blocked-chat",
            "window_name": "rpd",
            "metric": "requests",
            "limit_value": 500,
            "used_value": 429,
            "reset_at_utc": to_iso_utc(reset_at),
            "blocked_until_utc": to_iso_utc(reset_at),
            "source": "provider_header",
            "tier_unavailable": False,
            "updated_at_utc": to_iso_utc(now),
        }
    )


def _write_discovery_cache(cache_path: Path, ret_path: Path) -> None:
    ret_path.write_text(json.dumps({"retired_models": []}), encoding="utf-8")
    save_provider_models_cache(
        cache_path,
        {
            "version": 1,
            "ttl_seconds": 86400,
            "providers": {
                "synth_router|https://synth-router.invalid/v1": {
                    "provider": "synth_router",
                    "endpoint_url": "https://synth-router.invalid/v1",
                    "reachable": True,
                    "discovered_models": [
                        "synth_router/base:free",
                        "synth_org/synth_paid_model",
                        "synth_org/synth_free_model:free",
                        "synth_router/free",
                        "synth-lyria-realtime",
                        "synth-audio-tts-1",
                    ],
                },
                "synth_per_model|https://synth-pm.invalid/v1": {
                    "provider": "synth_per_model",
                    "endpoint_url": "https://synth-pm.invalid/v1",
                    "reachable": True,
                    "discovered_models": [
                        "synth_pm_base_chat",
                        "synth_pm_disc_chat_1",
                        "synth_pm_disc_chat_2",
                        "synth_pm_disc_chat_3",
                    ],
                },
            },
        },
    )


def _validate_pm_discovery_lanes(planned: list[Mapping[str, Any]]) -> list[str]:
    pm_disc = [
        item
        for item in planned
        if item.get("is_discovered_candidate") and item.get("provider") == "synth_per_model"
    ]
    expected_pm_count = 3
    if len(pm_disc) != expected_pm_count or {str(i["lane_key"]) for i in pm_disc} != {
        "synth_per_model:discovery"
    }:
        return [f"per_model discovery lanes not grouped cleanly: {pm_disc!r}"]
    return []


def _validate_discovery_plan(plan: Mapping[str, Any], summary: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    planned = [*plan["expiring_first_wave"], *plan["standard_cloud_wave"]]
    planned_models = {str(item["upstream_model"]) for item in planned}
    if "synth_org/synth_paid_model" in planned_models:
        errors.append("paid model admitted under $0.00 free_model_id_patterns discovery")
    if not {"synth_org/synth_free_model:free", "synth_router/free"}.issubset(planned_models):
        errors.append(f"free discovery candidates missing from plan: {sorted(planned_models)!r}")
    if {"synth-lyria-realtime", "synth-audio-tts-1"} & planned_models:
        errors.append("non-chat modality model admitted into drain discovery plan")
    errors.extend(_validate_pm_discovery_lanes(planned))
    if "synth-blocked-chat" in planned_models:
        errors.append("actively blocked_until_utc quota window admitted at drain plan time")
    if summary.get("catalogs_mutated") is not False:
        errors.append(f"expected catalogs_mutated=False, got {summary.get('catalogs_mutated')!r}")
    return errors


def check_zero_cost_discovery_hygiene_and_catalog_immutability() -> list[str]:
    """Verify Invariant 5: $0.00 discovery filters, modality deferral, and blocked exclusion."""
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    ends = now + timedelta(hours=4)
    reset_at = datetime(2026, 6, 2, 0, 0, 0, tzinfo=UTC)
    engine, store = make_memory_engine(now)
    _seed_blocked_window(store, now, reset_at)
    models = {
        "models": [
            synth_cloud_slot(
                "synth_router_base",
                provider="synth_router",
                endpoint_url="https://synth-router.invalid/v1",
                upstream_model="synth_router/base:free",
            ),
            synth_cloud_slot(
                "synth_pm_base",
                provider="synth_per_model",
                endpoint_url="https://synth-pm.invalid/v1",
                upstream_model="synth_pm_base_chat",
            ),
            synth_cloud_slot(
                "synth_blocked_slot",
                provider="synth_blocked",
                endpoint_url="https://synth-blocked.invalid/v1",
                upstream_model="synth-blocked-chat",
            ),
        ]
    }
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_path = root / "provider_models_cache.json"
            ret_path = root / "models_retired.json"
            _write_discovery_cache(cache_path, ret_path)
            absent_wh = root / "absent_warehouse.sqlite"
            plan = build_drain_plan(
                engine,
                models,
                mode="calibrate",
                started_at_utc=now,
                ends_at_utc=ends,
                max_cost_usd=0.0,
                provider_cache_path=cache_path,
                retired_models_path=ret_path,
                analytics_db_path=absent_wh,
                workspace_root=Path("."),
            )
            summary = run_drain_session(
                engine,
                models,
                mode="calibrate",
                for_duration="4h",
                now=now,
                dry_run=True,
                reports_dir=root,
                max_cost_usd=0.0,
                provider_cache_path=cache_path,
                retired_models_path=ret_path,
                analytics_db_path=absent_wh,
                workspace_root=Path("."),
            )
    finally:
        store.close()
    return _validate_discovery_plan(plan, summary)


__all__ = ["check_zero_cost_discovery_hygiene_and_catalog_immutability"]
