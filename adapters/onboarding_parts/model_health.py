"""Catalog-driven model-health proposals with human-approved apply."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.onboarding_parts.local_roster_hygiene import (
    format_local_roster_hygiene_lines,
    inspect_local_ollama_roster_hygiene,
)
from adapters.onboarding_parts.model_health_recency import (
    replacement_model_ids,
    retired_upstreams_for_provider,
)
from adapters.onboarding_parts.model_health_signals import (
    CHRONIC_FAILURE_IDS,
    _read_object,
    collect_failure_counts,
    default_maintain_recency_window_seconds,
    evaluate_pause_eligibility,
)
from adapters.onboarding_parts.provider_discovery import (
    format_provider_discovery_line,
    maybe_discover_cloud_models,
)
from adapters.quota_parts.trickle import active_aimd_policy_or_default
from adapters.transport import GenericCatalogModelAdapter, HttpProbeCallable
from mprovenAI.harness.catalog_hygiene import iter_catalog_source_files
from mprovenAI.harness.runtime_policy import redact_payload_values
from mprovenAI.harness.validate import load_schema, validate_payload

DEFAULT_REPEAT_THRESHOLD = int(active_aimd_policy_or_default().repeated_pressure_threshold)
_PROBE_TIMEOUT_SECONDS = 5  # safety-invariant: bounded model-health GET probe timeout
ProbeFn = Callable[[Mapping[str, Any]], Sequence[str]]


@dataclass(frozen=True)
class ModelHealthRequest:
    """Inputs for one model-health inspection."""

    workspace_root: Path = Path(".")
    apply: bool = False
    probe: bool = False
    quota_state_path: Path | None = None
    routing_feedback_path: Path | None = None
    schema_path: Path | None = None
    repeat_threshold: int = DEFAULT_REPEAT_THRESHOLD
    refresh_models: bool = False
    provider_cache_path: Path | None = None
    analytics_db_path: Path | None = None
    eval_traces_path: Path | None = None
    recency_window_seconds: float | None = None
    now: float | None = None


def _load_slots(workspace: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Path]]:
    """Return model entries and the shard path that stores each model id."""
    slots: dict[str, dict[str, Any]] = {}
    locations: dict[str, Path] = {}
    for path in iter_catalog_source_files(workspace / "catalogs" / "models.json"):
        document = _read_object(path)
        models = document.get("models")
        if not isinstance(models, list):
            continue
        for model in models:
            if not isinstance(model, Mapping):
                continue
            model_id = model.get("model_id")
            if isinstance(model_id, str) and model_id.strip():
                slots[model_id] = dict(model)
                locations[model_id] = path
    return slots, locations


def _probe_slot_models(slot: Mapping[str, Any]) -> list[str]:
    """Probe one slot ``/models`` list and return discovered upstream ids."""
    adapter = GenericCatalogModelAdapter.for_catalog_models({"models": [slot]})
    result = adapter.probe_endpoint_reachability(
        slot,
        health_paths=("/models",),
        timeout_seconds=_PROBE_TIMEOUT_SECONDS,
    )
    raw = result.get("discovered_models") if isinstance(result, Mapping) else None
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _proposal(
    slot: Mapping[str, Any],
    counts: Mapping[str, int],
    shard: Path,
    workspace: Path,
    replacements: Sequence[str],
) -> dict[str, Any]:
    """Build one plain-English pause proposal."""
    active = [f"{name} x{counts[name]}" for name in CHRONIC_FAILURE_IDS if counts.get(name, 0) > 0]
    detail = ", ".join(active)
    model_id = str(slot.get("model_id"))
    summary = f"Propose status paused for {model_id} after repeated outcomes ({detail})."
    if replacements:
        summary += " Reachable /models ids: " + ", ".join(replacements) + "."
    try:
        relative = shard.resolve().relative_to(workspace.resolve()).as_posix()
    except ValueError:
        relative = str(shard)
    return {
        "model_id": model_id,
        "action": "pause",
        "proposed_status": "paused",
        "current_status": str(slot.get("status") or ""),
        "failure_counts": {key: int(counts.get(key, 0)) for key in CHRONIC_FAILURE_IDS},
        "suggested_upstream_models": list(replacements),
        "shard_path": relative,
        "summary": summary,
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically replace ``path`` with formatted UTF-8 JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2) + "\n"
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temporary, path)


def _apply_pauses(
    workspace: Path,
    proposals: Sequence[Mapping[str, Any]],
    locations: Mapping[str, Path],
    schema_path: Path,
) -> tuple[list[str], list[str]]:
    """Validate and write paused status for proposed slots, grouped by shard."""
    schema = load_schema(schema_path)
    by_shard: dict[Path, set[str]] = {}
    for proposal in proposals:
        model_id = str(proposal.get("model_id") or "")
        shard = locations.get(model_id)
        if shard is not None and model_id:
            by_shard.setdefault(shard, set()).add(model_id)
    written: list[str] = []
    errors: list[str] = []
    for shard, model_ids in sorted(by_shard.items(), key=lambda item: str(item[0])):
        document = _read_object(shard)
        if not isinstance(document.get("models"), list):
            errors.append(f"{shard.name}: models collection missing")
            continue
        updated = json.loads(json.dumps(document))
        for model in updated["models"]:
            if isinstance(model, dict) and model.get("model_id") in model_ids:
                model["status"] = "paused"
        shard_errors = validate_payload(updated, schema)
        if shard_errors:
            errors.extend(f"{shard.name}: {item}" for item in shard_errors)
            continue
        _atomic_write_json(shard, updated)
        try:
            written.append(shard.resolve().relative_to(workspace.resolve()).as_posix())
        except ValueError:
            written.append(str(shard))
    return written, errors


def _suggestions(
    slot: Mapping[str, Any],
    *,
    probe: bool,
    probe_fn: ProbeFn | None,
    workspace: Path | None = None,
) -> list[str]:
    """Return replacement upstream ids when probing is enabled, omitting retired IDs."""
    if not probe:
        return []
    fn = probe_fn or _probe_slot_models
    try:
        discovered = list(fn(slot))
    except (OSError, TimeoutError, ValueError, RuntimeError):
        return []
    retired = (
        retired_upstreams_for_provider(workspace, str(slot.get("provider") or ""))
        if workspace is not None
        else set()
    )
    return replacement_model_ids(slot, discovered, retired)


_replacement_ids = replacement_model_ids
_retired_upstreams_for_provider = retired_upstreams_for_provider


def _build_proposals(  # noqa: PLR0913
    counts: Mapping[str, Mapping[str, int]],
    slots: Mapping[str, Mapping[str, Any]],
    locations: Mapping[str, Path],
    workspace: Path,
    threshold: int,
    *,
    probe: bool,
    probe_fn: ProbeFn | None,
) -> list[dict[str, Any]]:
    """Build pause proposals for non-paused slots breaching the repeat threshold."""
    proposals: list[dict[str, Any]] = []
    for model_id in sorted(counts):
        slot = slots[model_id]
        if str(slot.get("status") or "") == "paused":
            continue
        tally = counts[model_id]
        if any(tally[name] >= threshold for name in CHRONIC_FAILURE_IDS):
            sugg = _suggestions(slot, probe=probe, probe_fn=probe_fn, workspace=workspace)
            proposals.append(_proposal(slot, tally, locations[model_id], workspace, sugg))
    return proposals


def maintain_model_slots(
    request: ModelHealthRequest | None = None,
    *,
    probe_fn: ProbeFn | None = None,
    cloud_probe_transport: HttpProbeCallable | None = None,
    local_discovery: Mapping[str, Any] | None = None,
    local_probe_transport: HttpProbeCallable | None = None,
) -> dict[str, Any]:
    """Inspect ledgers and propose paused status for chronically failing slots."""
    req = request or ModelHealthRequest()
    workspace = Path(req.workspace_root)
    quota_path = req.quota_state_path or (workspace / "ledger" / "quota_state.json")
    feedback_path = req.routing_feedback_path or (workspace / "ledger" / "routing_feedback.json")
    schema_path = req.schema_path or (workspace / "catalogs" / "schemas" / "models.json")
    slots, locations = _load_slots(workspace)
    window_s = (
        default_maintain_recency_window_seconds()
        if req.recency_window_seconds is None
        else max(0.0, float(req.recency_window_seconds))
    )
    counts, suppressed = evaluate_pause_eligibility(
        _read_object(quota_path),
        _read_object(feedback_path),
        set(slots),
        slots_by_id=slots,
        eval_traces_path=req.eval_traces_path,
        now=req.now,
        recency_window_seconds=window_s,
    )
    threshold = max(1, int(req.repeat_threshold))
    proposals = _build_proposals(
        counts, slots, locations, workspace, threshold, probe=req.probe, probe_fn=probe_fn
    )
    written: list[str] = []
    errors: list[str] = []
    if req.apply and proposals:
        if not schema_path.is_file():
            errors.append(f"schema missing: {schema_path}")
        else:
            written, errors = _apply_pauses(workspace, proposals, locations, schema_path)
    status = "blocked" if errors else "applied" if written else "dry_run"
    cloud_disc = maybe_discover_cloud_models(
        {"models": list(slots.values())},
        slot_diagnostics=None,
        opts={
            "workspace_root": workspace,
            "refresh_models": req.refresh_models,
            "provider_cache_path": req.provider_cache_path,
            "cloud_probe_transport": cloud_probe_transport,
        },
    )
    effective_local_disc = local_discovery
    if effective_local_disc is None and local_probe_transport is None and not req.probe:
        effective_local_disc = {"any_reachable": False, "discovered_models": []}
    local_hygiene = inspect_local_ollama_roster_hygiene(
        workspace,
        models_catalog={"models": list(slots.values())},
        local_discovery=effective_local_disc,
        analytics_db_path=req.analytics_db_path,
        routing_feedback_path=feedback_path,
        probe_transport=local_probe_transport,
    )
    report: dict[str, Any] = {
        "status": status,
        "dry_run": status != "applied",
        "catalogs_mutated": bool(written),
        "repeat_threshold": threshold,
        "recency_window_seconds": window_s,
        "proposals": proposals,
        "suppressed_proposals": suppressed,
        "provider_model_discovery": cloud_disc,
        "local_roster_hygiene": local_hygiene,
        "written_files": written,
        "errors": errors,
        "summary": _summary_sentence(status, proposals),
    }
    return dict(redact_payload_values(report, redact_pii=True))


def _summary_sentence(status: str, proposals: Sequence[Mapping[str, Any]]) -> str:
    """Return one affirmative summary sentence for the maintenance card."""
    if status == "blocked":
        return "Schema validation kept the model shards unchanged."
    if not proposals:
        return "Every inspected slot is inside the healthy repeat threshold."
    if status == "applied":
        return f"Updated {len(proposals)} slot(s) to paused after schema validation."
    return f"Prepared {len(proposals)} pause proposal(s). Pass --apply to write them."


def format_model_health_summary(report: Mapping[str, Any]) -> str:
    """Render a compact plain-English model-health card."""
    redacted = dict(redact_payload_values(dict(report), redact_pii=True))
    mode = "apply" if redacted.get("catalogs_mutated") else "dry-run"
    lines = [
        "=== mprovenAI Model Health Maintenance ===",
        f"Status: {redacted.get('status', 'dry_run')}",
        f"Mode: {mode}",
        f"Proposals: {len(redacted.get('proposals') or [])}",
    ]
    proposals = redacted.get("proposals")
    if isinstance(proposals, list):
        for item in proposals:
            if isinstance(item, Mapping):
                lines.append(f"  - {item.get('summary', item.get('model_id', 'slot'))}")
    if disc_line := format_provider_discovery_line(redacted.get("provider_model_discovery")):
        lines.append(disc_line)
    lines.extend(format_local_roster_hygiene_lines(redacted.get("local_roster_hygiene")))
    errors = redacted.get("errors")
    if isinstance(errors, list) and errors:
        lines.append("Validation notes: " + "; ".join(str(item) for item in errors))
    written = redacted.get("written_files")
    if isinstance(written, list) and written:
        lines.append("Written files: " + ", ".join(str(item) for item in written))
    lines.append(str(redacted.get("summary") or ""))
    return "\n".join(lines)


__all__ = [
    "CHRONIC_FAILURE_IDS",
    "DEFAULT_REPEAT_THRESHOLD",
    "ModelHealthRequest",
    "collect_failure_counts",
    "format_model_health_summary",
    "maintain_model_slots",
]
