"""One-command dry-run and atomic ``--apply`` model slot onboarding CLI helper."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.ingest_parts.companion_synth import (
    synthesize_model_capability_record,
    synthesize_model_onboarding_profile,
)
from adapters.ingest_parts.companions import (
    MODEL_CAPABILITIES_CATALOG,
    ONBOARDING_PROFILES_CATALOG,
    _atomic_write_compact_json,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import redact_payload_values, scan_payload_sensitive_data
from mprovenAI.harness.validate import load_schema, validate_payload

from .model_onboard_synth import (
    ModelOnboardRequest,
    select_target_model_shard,
    synthesize_model_entry,
)

_PRIVACY_TIERS: tuple[str, ...] = (
    "local_only",
    "vpc_isolated",
    "cloud_zero_retention",
    "cloud_standard",
)


def _validate_doc(doc: Mapping[str, Any], schema_path: Path, label: str) -> list[str]:
    if not schema_path.is_file():
        return [f"{label}: schema missing on disk ({schema_path})"]
    errs = [f"{label}: {e}" for e in validate_payload(dict(doc), load_schema(schema_path))]
    serialized = json.dumps(doc, sort_keys=True)
    if framing := negative_framing_detector(serialized):
        errs.append(f"{label}: negative framing hits {framing}")
    if drift := stateful_drift_detector(serialized):
        errs.append(f"{label}: stateful drift hits {drift}")
    if sensitive := scan_payload_sensitive_data(doc, check_pii=True):
        errs.append(f"{label}: unredacted sensitive data {sorted(set(sensitive))}")
    return errs


def _load_json_dict(path: Path, default_key: str) -> dict[str, Any]:
    if not path.is_file():
        return {default_key: []}
    parsed = json.loads(path.read_text(encoding="utf-8"))
    return dict(parsed) if isinstance(parsed, Mapping) else {default_key: []}


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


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
    model_entry, is_local = synthesize_model_entry(request, existing)
    slot_id = str(model_entry["model_id"])
    cap_rec = synthesize_model_capability_record(model_entry)
    prof_rec = synthesize_model_onboarding_profile(model_entry)
    target_shard = select_target_model_shard(ws, is_local=is_local)
    cap_path = cat_dir / MODEL_CAPABILITIES_CATALOG
    prof_path = cat_dir / ONBOARDING_PROFILES_CATALOG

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
        doc = _load_json_dict(path, key)
        updated = {**doc, key: [*list(doc.get(key) or ()), rec]}
        errors.extend(_validate_doc(updated, schema_p, label))
        staged.append((path, updated))

    written: list[str] = []
    if request.apply and not errors:
        for path, doc in staged:
            _atomic_write_compact_json(path, doc)
            written.append(_rel_posix(path, ws))
    status = "blocked" if errors else ("applied" if written else "dry_run")
    report: dict[str, Any] = {
        "status": status,
        "dry_run": status != "applied",
        "catalogs_mutated": bool(written),
        "slot_id": slot_id,
        "target_shard": _rel_posix(target_shard, ws),
        "model_entry": model_entry,
        "model_capability": cap_rec,
        "onboarding_profile": prof_rec,
        "written_files": written,
        "errors": errors,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def format_model_onboard_summary(report: Mapping[str, Any]) -> str:
    """Render a compact plain-English summary for ``adapters.cli onboard-model``."""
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
    return "\n".join(lines)


def add_onboard_model_parser(verbs: Any) -> None:
    """Register the ``onboard-model`` verb on ``adapters.cli``."""
    parser = verbs.add_parser(
        "onboard-model", help="Synthesize and validate a model slot plus 3NF companions."
    )
    parser.add_argument("--provider", required=True, help="Provider identifier.")
    parser.add_argument("--upstream-model", required=True, help="Upstream model ID or local tag.")
    parser.add_argument("--slot-id", default=None, help="Optional explicit model_id.")
    parser.add_argument("--endpoint-url", default=None, help="Optional explicit endpoint_url.")
    parser.add_argument("--secret-ref", default=None, help="Optional secret:// reference.")
    parser.add_argument("--privacy-tier", choices=_PRIVACY_TIERS, default=None)
    parser.add_argument(
        "--tier", default=None, help="Model tier (local, fast, balanced, reasoning)."
    )
    parser.add_argument("--apply", action="store_true", help="Write validated catalogs atomically.")
    parser.add_argument("--workspace", default=".", metavar="PATH")
    parser.add_argument("--json", action="store_true", dest="json_output")


def handle_onboard_model(args: argparse.Namespace) -> int:
    """Dispatch ``python -m adapters.cli onboard-model``."""
    report = onboard_model_slot(
        ModelOnboardRequest(
            provider=str(args.provider),
            upstream_model=str(args.upstream_model),
            slot_id=getattr(args, "slot_id", None),
            endpoint_url=getattr(args, "endpoint_url", None),
            secret_ref=getattr(args, "secret_ref", None),
            privacy_tier=getattr(args, "privacy_tier", None),
            tier=getattr(args, "tier", None),
            apply=bool(getattr(args, "apply", False)),
            workspace_root=Path(str(getattr(args, "workspace", "."))),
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
    "handle_onboard_model",
    "onboard_model_slot",
]
