"""Read-only OSS pattern scout orchestrator with dry-run ingest preview and safe staging."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver
from adapters.ingest_parts.pipeline import ingest_candidate_batch
from adapters.transport import HttpProbeCallable
from mprovenAI.harness.runtime_policy import redact_payload_values

from .assessment import evaluate_oss_candidate
from .sources import (
    DEFAULT_OSS_SCOUT_TIMEOUT_SECONDS,
    fetch_github_repo_candidate,
    load_oss_candidates_input,
)


def _guard_outside_catalogs(path: Path) -> None:
    if "catalogs" in [part.lower() for part in path.resolve().parts]:
        raise ValueError(f"OSS scout staging path must stay outside catalogs/: {path}")


def _write_staged_proposals_atomically(path: Path, payload: Mapping[str, Any]) -> str:
    _guard_outside_catalogs(path)
    redacted = dict(redact_payload_values(dict(payload), redact_pii=True))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(redacted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path.as_posix()


def _collect_candidates(  # noqa: PLR0913
    *,
    repos: Sequence[str],
    manifest_input: Path | str | Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    candidates: Sequence[Mapping[str, Any]],
    http_transport: HttpProbeCallable | None,
    secret_resolver: SecretResolver | None,
    preferred_secret_backend: str | None,
    secrets_catalog: Mapping[str, Any] | None,
    timeout_seconds: int,
    fetch_readme: bool,
    environment: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    collected: list[dict[str, Any]] = [dict(c) for c in candidates if isinstance(c, Mapping)]
    statuses: list[dict[str, Any]] = []
    errors: list[str] = []

    if manifest_input is not None:
        loaded, err = load_oss_candidates_input(manifest_input)
        if err is not None:
            errors.append(err)
        else:
            collected.extend(loaded)
            statuses.append({"source": "manifest", "status": "ok", "count": len(loaded)})

    for repo in repos:
        cand, st = fetch_github_repo_candidate(
            repo,
            http_transport=http_transport,
            secret_resolver=secret_resolver,
            preferred_secret_backend=preferred_secret_backend,
            secrets_catalog=secrets_catalog,
            timeout_seconds=timeout_seconds,
            fetch_readme=fetch_readme,
            environment=environment,
        )
        statuses.append(st)
        if cand is not None:
            collected.append(cand)
    return collected, statuses, errors


def _summarize_assessment_counts(assessments: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = {
        "total": len(assessments),
        "adopt_behind_adapter": 0,
        "review_required": 0,
        "reject": 0,
    }
    for row in assessments:
        decision = str(row.get("adoption_decision") or "")
        if decision in counts:
            counts[decision] += 1
    return counts


def scout_oss_patterns(  # noqa: PLR0913
    *,
    workspace_root: Path | str = Path("."),
    repos: Sequence[str] = (),
    manifest_input: Path | str | Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    candidates: Sequence[Mapping[str, Any]] = (),
    stage_out: Path | str | None = None,
    http_transport: HttpProbeCallable | None = None,
    secret_resolver: SecretResolver | None = None,
    preferred_secret_backend: str | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    timeout_seconds: int = DEFAULT_OSS_SCOUT_TIMEOUT_SECONDS,
    fetch_readme: bool = True,
    environment: str = "local",
) -> dict[str, Any]:
    """Scout OSS repositories and patterns read-only, recording license and security fit."""
    root = Path(workspace_root)
    collected, source_statuses, errors = _collect_candidates(
        repos=repos,
        manifest_input=manifest_input,
        candidates=candidates,
        http_transport=http_transport,
        secret_resolver=secret_resolver,
        preferred_secret_backend=preferred_secret_backend,
        secrets_catalog=secrets_catalog,
        timeout_seconds=timeout_seconds,
        fetch_readme=fetch_readme,
        environment=environment,
    )
    assessments = [evaluate_oss_candidate(item) for item in collected]
    proposed_tools = [
        dict(row["proposed_tool_entry"])
        for row in assessments
        if isinstance(row.get("proposed_tool_entry"), Mapping)
    ]
    ingest_preview = (
        ingest_candidate_batch(
            {"tools": proposed_tools}, workspace_root=root, source="oss_scout", apply=False
        )
        if proposed_tools
        else None
    )
    staged_file = (
        _write_staged_proposals_atomically(
            Path(stage_out),
            {
                "source": "oss_scout",
                "approval_required": True,
                "catalogs_mutated": False,
                "tools": proposed_tools,
                "assessments": assessments,
            },
        )
        if stage_out is not None
        else None
    )
    report: dict[str, Any] = {
        "status": "error" if errors and not assessments else "ok",
        "approval_required": True,
        "catalogs_mutated": False,
        "sources": source_statuses,
        "counts": _summarize_assessment_counts(assessments),
        "assessments": assessments,
        "proposed_tools": proposed_tools,
        "ingest_dry_run_preview": ingest_preview,
        "staged_proposal_path": staged_file,
        "errors": errors,
    }
    return dict(redact_payload_values(report, redact_pii=True))


__all__ = ["scout_oss_patterns"]
