"""Dry-run and publish triage pipeline: classify, draft, review, and stage."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

from .classify import classify_item
from .complete import CompleterConfig, build_live_completer
from .draft import stage_catalog_batch
from .gdoc_reader import read_idea_hopper
from .items import IntakeItem
from .ledger import (
    LEDGER_RELATIVE,
    load_triage_ledger,
    remember_rows,
    save_triage_ledger,
    select_for_run,
)
from .path_reader import read_intake_path
from .prompts import contract_id_excerpt, contract_schema_excerpt
from .publish import PublishHooks, publish_ready_batch
from .routing import choose_triage_panel

CompleteFn = Callable[[str, str, str], str]
Notice = Callable[[str], None]


@dataclass(frozen=True)
class TriageRequest:
    """Inputs for one triage invocation."""

    workspace_root: Path = Path(".")
    from_paths: tuple[str, ...] = ()
    from_gdoc: bool = False
    limit: int = 5
    reprocess: bool = False
    reprocess_staged: bool = False
    ledger_path: Path | None = None
    staged_dir: Path | None = None
    complete: CompleteFn | None = None
    slots: tuple[str, ...] | None = None
    environ: Mapping[str, str] | None = None
    notice: Notice | None = None
    secret_backend: str | None = None
    publish: bool = False
    keep_hopper_cards: bool = False
    publish_hooks: PublishHooks | None = None
    harness_id: str = "dev"
    stakes: str | None = None


def run_triage(request: TriageRequest | None = None) -> dict[str, Any]:
    """Classify a limited intake batch and stage one validated planned catalog batch."""
    req = request or TriageRequest()
    workspace = Path(req.workspace_root)
    notice = req.notice or print
    environ = os.environ if req.environ is None else req.environ
    items = _collect_items(req, notice, environ)
    ledger_path = req.ledger_path or (workspace / LEDGER_RELATIVE)
    ledger = load_triage_ledger(ledger_path)
    pending = select_for_run(
        items,
        ledger,
        reprocess=req.reprocess,
        limit=req.limit,
        publish=req.publish,
        reprocess_staged=req.reprocess_staged,
    )
    if not pending:
        return _report(
            items,
            [],
            "",
            None,
            "",
            "Every selected idea hash is already recorded. "
            "Pass --publish or --reprocess-staged to run staged dry-run items.",
        )
    panel = _resolve_panel(workspace, req) if req.slots is None else {}
    slots = req.slots if req.slots is not None else tuple(panel.get("ranked_slots") or ())
    try:
        complete = req.complete or _live_complete(workspace, req.secret_backend, environ)
    except ValueError as exc:
        return _report(items, [], "", None, "", str(exc), status="held")
    excerpts = (contract_id_excerpt(workspace), contract_schema_excerpt(workspace))
    rows, winners = _classify_rows(pending, slots, complete, excerpts[0])
    catalog = _stage_winners(winners, slots, complete, workspace, excerpts, rows, panel)
    run_id = _run_id(pending)
    staged_path = _maybe_stage(req, workspace, run_id, catalog)
    _persist(ledger_path, ledger, rows, run_id)
    extra = publish_ready_batch(
        publish=req.publish,
        catalog=catalog,
        rows=rows,
        run_id=run_id,
        ledger_path=ledger_path,
        workspace=workspace,
        hooks=req.publish_hooks,
        notice=notice,
        environ=environ,
        keep_hopper_cards=req.keep_hopper_cards,
    )
    report = _report(items, rows, staged_path, catalog, run_id, _summary(rows, staged_path))
    return _with_publish(report, extra)


def _collect_items(
    request: TriageRequest, notice: Notice, environ: Mapping[str, str]
) -> list[IntakeItem]:
    """Read path inputs and the optional idea-hopper document."""
    items: list[IntakeItem] = []
    for raw_path in request.from_paths:
        items.extend(read_intake_path(raw_path))
    if request.from_gdoc:
        items.extend(read_idea_hopper(environ, notice, workspace=request.workspace_root))
    return items


def _classify_rows(
    pending: Sequence[IntakeItem],
    slots: Sequence[str],
    complete: CompleteFn,
    excerpt: str,
) -> tuple[list[dict[str, str]], list[IntakeItem]]:
    """Classify each pending item and collect catalog winners."""
    rows: list[dict[str, str]] = []
    winners: list[IntakeItem] = []
    for item in pending:
        classified = classify_item(item, slots, complete, excerpt)
        rows.append(_row(item, classified, "classified"))
        if classified["bucket"] == "mprovenai_catalog":
            winners.append(item)
    return rows, winners


def _stage_winners(  # noqa: PLR0913, PLR0917
    winners: Sequence[IntakeItem],
    slots: Sequence[str],
    complete: CompleteFn,
    workspace: Path,
    excerpts: tuple[str, str],
    rows: list[dict[str, str]],
    panel: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Draft catalog winners and mark their rows with the batch status."""
    if not winners:
        return None
    raw_policy = panel.get("policy")
    policy: Mapping[str, Any] = raw_policy if isinstance(raw_policy, Mapping) else {}
    catalog = stage_catalog_batch(
        winners,
        slots,
        complete,
        workspace,
        excerpts,
        reviewer_slots=panel.get("reviewers"),
        fallback_reviewers=panel.get("fallback_reviewers"),
        provider_by_slot=panel.get("provider_by_slot"),
        stakes=str(policy.get("stakes") or "low"),
        reviewer_count=int(policy.get("reviewer_count") or 1),
    )
    status = str(catalog.get("status") or "held")
    for row in rows:
        if row.get("bucket") == "mprovenai_catalog":
            row["status"] = status
    return catalog


def _maybe_stage(
    request: TriageRequest,
    workspace: Path,
    run_id: str,
    catalog: Mapping[str, Any] | None,
) -> str:
    """Write a validated batch under the staging directory."""
    if catalog is None or not catalog.get("staged") or not isinstance(catalog.get("batch"), dict):
        return ""
    directory = request.staged_dir or (workspace / "ledger" / "triage_staged")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{run_id}.json"
    payload = {
        "run_id": run_id,
        "dry_run": True,
        "catalogs_mutated": False,
        "target_status": "planned",
        "batch": catalog["batch"],
    }
    redacted = redact_payload_values(payload, redact_pii=True)
    document = dict(redacted) if isinstance(redacted, Mapping) else payload
    save_triage_ledger(path, document)
    return path.as_posix()


def _persist(
    path: Path, ledger: dict[str, Any], rows: Sequence[Mapping[str, Any]], run_id: str
) -> None:
    """Redact and store staged rows in the triage ledger ahead of publish confirmation."""
    moment = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    remember_rows(ledger, rows, run_id=run_id, processed_at=moment, published=False)
    redacted = redact_payload_values(ledger, redact_pii=True)
    document = dict(redacted) if isinstance(redacted, Mapping) else ledger
    save_triage_ledger(path, document)


def _resolve_panel(workspace: Path, request: TriageRequest) -> dict[str, Any]:
    """Resolve ranked slots and cross-provider reviewers from workspace catalogs and ledgers."""
    models, routers = _load_pair(workspace)
    if models is None:
        return {}
    caps, cap_err = load_catalog_payload(workspace / "catalogs" / "model_capabilities.json")
    profiles, prof_err = load_catalog_payload(workspace / "catalogs" / "onboarding_profiles.json")
    return choose_triage_panel(
        models,
        routers,
        model_capabilities=caps if cap_err is None else None,
        onboarding_profiles=profiles if prof_err is None else None,
        harnesses_catalog_path=workspace / "catalogs" / "harnesses.json",
        harness_id=request.harness_id,
        stakes=request.stakes,
        quota_state_path=workspace / "ledger" / "quota_state.json",
        routing_feedback_path=workspace / "ledger" / "routing_feedback.json",
    )


def _live_complete(
    workspace: Path, secret_backend: str | None, environ: Mapping[str, str]
) -> CompleteFn:
    """Build a transport completer that hands secrets to the selected backend."""
    models, _routers = _load_pair(workspace)
    entries = models.get("models") if isinstance(models, Mapping) else []
    if not isinstance(entries, list):
        return lambda _slot, _prompt, _stage: ""
    secrets, secret_err = load_catalog_payload(workspace / "catalogs" / "secrets.json")
    catalog = secrets if secret_err is None and isinstance(secrets, dict) else None
    return build_live_completer(
        entries,
        CompleterConfig(
            secret_backend=secret_backend,
            secrets_catalog=catalog,
            environ=environ,
        ),
    )


def _load_pair(workspace: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Load the models and routers catalogs."""
    models, model_err = load_catalog_payload(workspace / "catalogs" / "models.json")
    routers, router_err = load_catalog_payload(workspace / "catalogs" / "routers.json")
    if model_err or router_err:
        return None, None
    return models, routers


def _row(item: IntakeItem, classified: Mapping[str, str], status: str) -> dict[str, str]:
    """Build one ledger and summary row."""
    bucket = classified.get("bucket", "skip")
    lane = classified.get("pipeline_lane", "")
    row = {
        "item_id": item.item_id,
        "content_hash": item.content_hash,
        "source_type": item.source_type,
        "source_ref": item.source_ref,
        "title": item.title,
        "bucket": bucket,
        "rationale": classified.get("rationale", ""),
        "slot_id": classified.get("slot_id", ""),
        "status": status,
    }
    if lane:
        row["pipeline_lane"] = lane
    return row


def _run_id(items: Sequence[IntakeItem]) -> str:
    """Build a timestamped run id from the pending content hashes."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    digest = hashlib.sha256("".join(item.content_hash for item in items).encode()).hexdigest()[:8]
    return f"{stamp}-{digest}"


def _summary(rows: Sequence[Mapping[str, str]], staged_path: str) -> str:
    """Return one affirmative sentence for the run."""
    if staged_path:
        return "Validated planned batch is staged for review and a later ingest."
    if any(row.get("bucket") == "mprovenai_catalog" for row in rows):
        return "Catalog ideas stayed in review while schema validation completes on a later batch."
    return "Classified the selected ideas and recorded them in the triage ledger."


def _with_publish(report: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    """Merge a publish report and redact the combined payload."""
    if not extra:
        return report
    report.update(extra)
    redacted = redact_payload_values(report, redact_pii=True)
    return dict(redacted) if isinstance(redacted, Mapping) else report


def _report(  # noqa: PLR0913, PLR0917
    items: Sequence[IntakeItem],
    rows: Sequence[Mapping[str, Any]],
    staged_path: str,
    catalog: Mapping[str, Any] | None,
    run_id: str,
    summary: str,
    status: str = "completed",
) -> dict[str, Any]:
    """Assemble the redacted triage report."""
    report: dict[str, Any] = {
        "status": status,
        "dry_run": True,
        "catalogs_mutated": False,
        "run_id": run_id,
        "intake_count": len(items),
        "processed_count": len(rows),
        "staged_path": staged_path,
        "checker_verdict": (catalog or {}).get("checker_verdict", "skipped"),
        "ingest_status": (catalog or {}).get("ingest_status", ""),
        "rows": list(rows),
        "summary": summary,
    }
    if isinstance(catalog, Mapping) and isinstance(catalog.get("participants"), Mapping):
        report["participants"] = dict(catalog["participants"])
    redacted = redact_payload_values(report, redact_pii=True)
    return dict(redacted) if isinstance(redacted, Mapping) else report
