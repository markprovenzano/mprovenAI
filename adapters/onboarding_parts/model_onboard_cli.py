"""One-command dry-run, atomic ``--apply``, and ``--from-warehouse`` model slot onboarding CLI."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companion_shards import (
    MODEL_CAPABILITIES_CATALOG,
    ONBOARDING_PROFILES_CATALOG,
    select_capability_shard,
    select_onboarding_profile_shard,
)
from adapters.ingest_parts.companion_shards import (
    atomic_write_compact_json as _atomic_write_compact_json,
)
from adapters.ingest_parts.companion_synth import (
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
)
from adapters.ingest_parts.contract_export import CONTRACT_RELATIVE_PATH
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

from .model_onboard_pr import (
    refresh_ingestion_contract_if_present,
    restore_snapshot,
    snapshot_files,
)
from .model_onboard_shards import (
    load_json_doc,
    rel_posix,
    select_target_model_shard,
    validate_catalog_doc,
)
from .model_onboard_synth import ModelOnboardRequest, synthesize_model_entry
from .model_onboard_warehouse import (
    lookup_warehouse_eval_priors,
    onboard_models_from_warehouse,
)

_PRIVACY_TIERS: tuple[str, ...] = (
    "local_only",
    "vpc_isolated",
    "cloud_zero_retention",
    "cloud_standard",
)


def _resolve_request_with_priors(
    request: ModelOnboardRequest, ws: Path
) -> tuple[ModelOnboardRequest, bool]:
    priors = request.eval_priors_override
    if priors is None:
        priors = lookup_warehouse_eval_priors(
            ws,
            provider=request.provider,
            upstream_model=request.upstream_model,
            analytics_db_path=request.analytics_db_path,
        )
    if priors is None or request.eval_priors_override is not None:
        return request, priors is not None
    enriched = ModelOnboardRequest(
        provider=request.provider,
        upstream_model=request.upstream_model,
        slot_id=request.slot_id,
        endpoint_url=request.endpoint_url,
        secret_ref=request.secret_ref,
        secret_backend=request.secret_backend,
        privacy_tier=request.privacy_tier,
        tier=request.tier,
        apply=request.apply,
        workspace_root=ws,
        analytics_db_path=request.analytics_db_path,
        eval_priors_override=priors,
    )
    return enriched, True


def _apply_staged_writes(ws: Path, staged: Sequence[tuple[Path, dict[str, Any]]]) -> list[str]:
    """Write staged catalog shards atomically and refresh ``docs/INGESTION_CONTRACT.md``."""
    contract_path = ws / CONTRACT_RELATIVE_PATH
    snap_paths = [path for path, _doc in staged]
    if contract_path.is_file():
        snap_paths.append(contract_path)
    snapshot = snapshot_files(snap_paths)
    written: list[str] = []
    try:
        for path, doc in staged:
            _atomic_write_compact_json(path, doc)
            written.append(rel_posix(path, ws))
        if refreshed := refresh_ingestion_contract_if_present(ws):
            written.append(refreshed)
    except Exception:
        restore_snapshot(snapshot)
        raise
    return written


def onboard_model_slot(request: ModelOnboardRequest) -> dict[str, Any]:
    """Synthesize, validate, and optionally atomically apply one model slot + 3NF companions."""
    ws, cat_dir = Path(request.workspace_root), Path(request.workspace_root) / "catalogs"
    schemas_dir = cat_dir / "schemas"
    loaded_models, err = load_catalog_payload(cat_dir / "models.json")
    existing = (
        list(loaded_models.get("models") or ())
        if err is None and isinstance(loaded_models, Mapping)
        else []
    )
    effective_req, priors_seeded = _resolve_request_with_priors(request, ws)
    model_entry, is_local = synthesize_model_entry(effective_req, existing)
    slot_id = str(model_entry["model_id"])
    cap_rec = synthesize_model_capability_record(model_entry)
    prof_rec = synthesize_model_onboarding_profile(model_entry)
    target_shard = select_target_model_shard(
        ws, is_local=is_local, provider=request.provider, record=model_entry
    )
    cap_path = select_capability_shard(ws, cap_rec)
    prof_path = select_onboarding_profile_shard(ws, prof_rec)

    errors = (
        [f"model_id {slot_id!r} already exists in catalogs/models/"]
        if any(
            isinstance(e, Mapping) and str(e.get("model_id") or "").strip() == slot_id
            for e in existing
        )
        else []
    )
    targets = (
        (target_shard, "models", model_entry, schemas_dir / "models.json", target_shard.name),
        (
            cap_path,
            "model_capabilities",
            cap_rec,
            schemas_dir / MODEL_CAPABILITIES_CATALOG,
            MODEL_CAPABILITIES_CATALOG,
        ),
        (
            prof_path,
            "profiles",
            prof_rec,
            schemas_dir / ONBOARDING_PROFILES_CATALOG,
            ONBOARDING_PROFILES_CATALOG,
        ),
    )
    staged: list[tuple[Path, dict[str, Any]]] = []
    for path, key, rec, schema_p, label in targets:
        doc = load_json_doc(path, key)
        updated = {**doc, key: [*list(doc.get(key) or ()), rec]}
        errors.extend(validate_catalog_doc(updated, schema_p, label))
        staged.append((path, updated))

    written = _apply_staged_writes(ws, staged) if request.apply and not errors else []
    status = "blocked" if errors else ("applied" if written else "dry_run")
    report: dict[str, Any] = {
        "status": status,
        "dry_run": status != "applied",
        "catalogs_mutated": bool(written),
        "slot_id": slot_id,
        "target_shard": rel_posix(target_shard, ws),
        "warehouse_priors_seeded": priors_seeded,
        "model_entry": model_entry,
        "model_capability": cap_rec,
        "onboarding_profile": prof_rec,
        "written_files": written,
        "errors": errors,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def _format_warehouse_rows(cands: Any) -> list[str]:
    if not isinstance(cands, list) or not cands:
        return ["Zero eligible uncataloged chat models met current warehouse floors."]
    slot_width = max(
        len("Slot ID"),
        *(len(str(row.get("slot_id") or "")) for row in cands if isinstance(row, Mapping)),
    )
    header = f"{'Slot ID':<{slot_width}} {'Samples':>7} {'Pass':>7} {'Status':<8} {'Target Shard'}"
    rows = [header, "-" * max(len(header), slot_width + 64)]
    for row in cands:
        if not isinstance(row, Mapping):
            continue
        rows.append(
            f"{str(row.get('slot_id') or ''):<{slot_width}} "
            f"{int(row.get('sample_count') or 0):>7d} "
            f"{float(row.get('pass_rate') or 0.0):>6.1%} "
            f"{str(row.get('validation_status') or '?')[:8]:<8} "
            f"{row.get('target_shard') or ''}"
        )
    return rows


def _format_skipped_line(skipped: Any) -> str | None:
    if not isinstance(skipped, Mapping):
        return None
    parts = [f"{k}={int(v)}" for k, v in skipped.items() if isinstance(v, int) and v > 0]
    return f"Skipped: {', '.join(parts)}" if parts else None


def format_warehouse_onboard_summary(report: Mapping[str, Any]) -> str:
    """Render a compact plain-English summary for ``onboard-model --from-warehouse``."""
    redacted = dict(redact_payload_values(dict(report), redact_pii=True))
    mode = "apply" if redacted.get("catalogs_mutated") else "dry-run"
    lines = [
        "=== mprovenAI Warehouse Model Self-Graduation ===",
        (
            f"Status: {redacted.get('status', 'dry_run')} ({mode}) | "
            f"Floors: samples>={redacted.get('min_samples')}, "
            f"pass>={float(redacted.get('min_pass_rate') or 0.0):.0%}"
        ),
        *_format_warehouse_rows(redacted.get("candidates")),
    ]
    if skipped_line := _format_skipped_line(redacted.get("skipped_counts")):
        lines.append(skipped_line)
    if isinstance(pr_res := redacted.get("pr_result"), Mapping):
        lines.append(f"PR handoff: {pr_res.get('status')} — {pr_res.get('summary')}")
    if errs := redacted.get("errors"):
        lines.append("Validation notes: " + "; ".join(str(e) for e in errs))
    elif written := redacted.get("written_files"):
        lines.append("Written files: " + ", ".join(str(p) for p in written))
    lines.append(f"Catalogs mutated: {bool(redacted.get('catalogs_mutated', False))}")
    return "\n".join(lines)


def format_model_onboard_summary(report: Mapping[str, Any]) -> str:
    """Render a compact plain-English summary for ``adapters.cli onboard-model``."""
    if report.get("mode") == "from_warehouse":
        return format_warehouse_onboard_summary(report)
    redacted = dict(redact_payload_values(dict(report), redact_pii=True))
    mode = "apply" if redacted.get("catalogs_mutated") else "dry-run"
    entry = redacted.get("model_entry") or {}
    prov, upstream = entry.get("provider"), entry.get("upstream_model")
    lines = [
        "=== mprovenAI Model Slot Onboarding ===",
        f"Status: {redacted.get('status', 'dry_run')} ({mode})",
        f"Slot: {redacted.get('slot_id')} ({prov} / {upstream})",
        f"Target shard: {redacted.get('target_shard')}",
        f"3NF companions: catalogs/{MODEL_CAPABILITIES_CATALOG}, "
        f"catalogs/{ONBOARDING_PROFILES_CATALOG}",
    ]
    if errs := redacted.get("errors"):
        lines.append("Validation notes: " + "; ".join(str(e) for e in errs))
    elif written := redacted.get("written_files"):
        lines.append("Written files: " + ", ".join(str(p) for p in written))
    else:
        lines.append("Dry-run validated cleanly. Re-run with --apply to write all three catalogs.")
    lines.append(f"Catalogs mutated: {bool(redacted.get('catalogs_mutated', False))}")
    return "\n".join(lines)


def add_onboard_model_parser(verbs: Any) -> None:
    """Register the ``onboard-model`` verb on ``adapters.cli``."""
    parser = verbs.add_parser(
        "onboard-model", help="Synthesize and validate a model slot plus 3NF companions."
    )
    parser.add_argument("--provider", default=None, help="Provider identifier.")
    parser.add_argument("--upstream-model", default=None, help="Upstream model ID or local tag.")
    parser.add_argument("--slot-id", default=None, help="Optional explicit model_id.")
    parser.add_argument("--endpoint-url", default=None, help="Optional explicit endpoint_url.")
    parser.add_argument("--secret-ref", default=None, help="Optional secret:// reference.")
    parser.add_argument(
        "--secret-backend",
        default=None,
        metavar="ADAPTER_ID",
        help="Optional secret backend adapter ID aligning inherited secret:// references.",
    )
    parser.add_argument("--privacy-tier", choices=_PRIVACY_TIERS, default=None)
    parser.add_argument(
        "--tier", default=None, help="Model tier (local, fast, balanced, reasoning)."
    )
    parser.add_argument(
        "--from-warehouse",
        action="store_true",
        help="Discover and stage verified chat-capable uncataloged models from eval_warehouse.",
    )
    parser.add_argument("--min-samples", type=int, default=None, metavar="N")
    parser.add_argument("--min-pass-rate", type=float, default=None, metavar="FLOAT")
    parser.add_argument("--limit", type=int, default=None, metavar="N")
    parser.add_argument("--analytics-db", default=None, metavar="PATH")
    parser.add_argument(
        "--open-pr",
        action="store_true",
        help="With --apply --from-warehouse, gate-check and open a human-reviewed PR.",
    )
    parser.add_argument("--apply", action="store_true", help="Write validated catalogs atomically.")
    parser.add_argument("--workspace", default=".", metavar="PATH")
    parser.add_argument("--no-prompt", action="store_true")
    parser.add_argument("--json", action="store_true", dest="json_output")


def handle_onboard_model(args: argparse.Namespace) -> int:
    """Dispatch ``python -m adapters.cli onboard-model``."""
    workspace = Path(str(getattr(args, "workspace", ".")))
    if bool(getattr(args, "from_warehouse", False)):
        report = onboard_models_from_warehouse(
            workspace_root=workspace,
            analytics_db_path=getattr(args, "analytics_db", None),
            min_samples=getattr(args, "min_samples", None),
            min_pass_rate=getattr(args, "min_pass_rate", None),
            limit=getattr(args, "limit", None),
            secret_backend=getattr(args, "secret_backend", None),
            apply=bool(getattr(args, "apply", False)),
            open_pr=bool(getattr(args, "open_pr", False)),
        )
    else:
        provider = getattr(args, "provider", None)
        upstream = getattr(args, "upstream_model", None)
        if not provider or not upstream:
            print("Next steps: Pass --provider and --upstream-model, or pass --from-warehouse.")
            return 1
        report = onboard_model_slot(
            ModelOnboardRequest(
                provider=str(provider),
                upstream_model=str(upstream),
                slot_id=getattr(args, "slot_id", None),
                endpoint_url=getattr(args, "endpoint_url", None),
                secret_ref=getattr(args, "secret_ref", None),
                secret_backend=getattr(args, "secret_backend", None),
                privacy_tier=getattr(args, "privacy_tier", None),
                tier=getattr(args, "tier", None),
                apply=bool(getattr(args, "apply", False)),
                workspace_root=workspace,
                analytics_db_path=getattr(args, "analytics_db", None),
            )
        )
    rendered = (
        json.dumps(report, indent=2, sort_keys=True)
        if getattr(args, "json_output", False)
        else format_model_onboard_summary(report)
    )
    print(rendered)
    return 0 if report.get("status") in {"dry_run", "applied"} else 1


__all__ = [
    "ModelOnboardRequest",
    "add_onboard_model_parser",
    "format_model_onboard_summary",
    "format_warehouse_onboard_summary",
    "handle_onboard_model",
    "onboard_model_slot",
    "onboard_models_from_warehouse",
]
