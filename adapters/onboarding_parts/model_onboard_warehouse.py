"""Read-only eval_warehouse lookup and batch self-graduation for ``onboard-model``."""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from adapters.eval_parts.modality import classify_model_modality
from adapters.model_check_parts.model_lineage import canonical_provider_key, normalize_model_lineage
from adapters.onboarding_parts.provider_cache import norm_model_key
from adapters.promote_parts.pr_boundary import DEFAULT_REPO, CommandRunner
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

from .model_onboard_pr import GatesRunner, apply_and_maybe_open_pr
from .model_onboard_shards import stage_batch_candidates

ANALYTICS_DB_PATH_ENV = "MPROVEN_ANALYTICS_DB_PATH"
_DEFAULT_WAREHOUSE_SQLITE = Path("ledger/analytics/eval_warehouse.sqlite")


def resolve_onboard_warehouse_path(
    workspace_root: Path, analytics_db_path: Path | str | None = None
) -> Path | None:
    """Resolve an existing ``eval_warehouse.sqlite`` path isolated from live ledger in tests."""
    raw = analytics_db_path or os.environ.get(ANALYTICS_DB_PATH_ENV, "").strip() or None
    if raw is not None:
        return Path(raw) if Path(raw).is_file() else None
    if "unittest" in sys.modules:
        return None
    default_path = workspace_root / _DEFAULT_WAREHOUSE_SQLITE
    return default_path if default_path.is_file() else None


def _load_last_evaluated_map(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    sql = (
        "SELECT m.provider, m.upstream_model, MAX(t.observed_at_utc) "
        "FROM fact_trials t JOIN dim_models m ON m.model_sk = t.model_sk "
        "WHERE COALESCE(t.is_capability_trial, 1) = 1 "
        "AND COALESCE(t.excluded_from_capability, 0) = 0 "
        "GROUP BY m.provider, m.upstream_model"
    )
    try:
        rows = conn.execute(sql).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[tuple[str, str], str] = {}
    for prov, upstream, observed in rows:
        p_key, u_key = str(prov or "").strip().lower(), norm_model_key(str(upstream or ""))
        if p_key and u_key and isinstance(observed, str) and observed.strip():
            out[(p_key, u_key)] = observed.strip()
    return out


def _read_dossier_rows(db_path: Path) -> list[dict[str, Any]]:
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve().as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return []
    try:
        last_map = _load_last_evaluated_map(conn)
        raw_rows: list[tuple[Any, ...]] = []
        for sql in (
            "SELECT slot_id, provider, upstream_model, canonical_lineage, trial_count, pass_rate "
            "FROM v_model_behavior_dossier",
            "SELECT slot_id, provider, upstream_model, '' AS canonical_lineage, "
            "trial_count, pass_rate FROM v_model_behavior_dossier",
        ):
            try:
                raw_rows = list(conn.execute(sql).fetchall())
                break
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    records: list[dict[str, Any]] = []
    for slot_id, prov, upstream, lin, trials, pass_rate in raw_rows:
        prov_s, up_s = str(prov or "").strip(), str(upstream or "").strip()
        if not prov_s or prov_s.lower() == "unspecified" or not up_s:
            continue
        records.append(
            {
                "slot_id": str(slot_id or "").strip(),
                "provider": prov_s,
                "upstream_model": up_s,
                "canonical_lineage": str(lin or "").strip().lower()
                or normalize_model_lineage(up_s),
                "sample_count": int(trials or 0),
                "pass_rate": round(min(1.0, max(0.0, float(pass_rate or 0.0))), 4),
                "last_evaluated_at": last_map.get((prov_s.lower(), norm_model_key(up_s))),
            }
        )
    return records


def lookup_warehouse_eval_priors(
    workspace_root: Path,
    *,
    provider: str,
    upstream_model: str,
    analytics_db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return empirical ``eval_priors`` from ``eval_warehouse.sqlite`` when verified rows exist."""
    db_path = resolve_onboard_warehouse_path(workspace_root, analytics_db_path)
    if db_path is None:
        return None
    target_prov = canonical_provider_key(provider) or provider.strip().lower()
    target_key, target_lin = norm_model_key(upstream_model), normalize_model_lineage(upstream_model)
    total_samples, weighted_pass, latest = 0, 0.0, None
    for row in _read_dossier_rows(db_path):
        row_prov = canonical_provider_key(row["provider"]) or row["provider"].lower()
        same_model = norm_model_key(row["upstream_model"]) == target_key or (
            bool(target_lin) and row["canonical_lineage"] == target_lin
        )
        if row_prov != target_prov or not same_model or row["sample_count"] <= 0:
            continue
        total_samples += row["sample_count"]
        weighted_pass += row["sample_count"] * row["pass_rate"]
        obs = row.get("last_evaluated_at")
        if obs and (latest is None or str(obs) > str(latest)):
            latest = str(obs)
    if total_samples <= 0:
        return None
    return {
        "gate_pass_rate": round(weighted_pass / total_samples, 4),
        "sample_count": total_samples,
        "last_evaluated_at": latest,
    }


def resolve_warehouse_graduation_floors(
    workspace_root: Path, *, min_samples: int | None = None, min_pass_rate: float | None = None
) -> tuple[int, float]:
    """Read sample and pass-rate graduation floors dynamically from eval_benchmarks policy."""
    loaded, err = load_catalog_payload(workspace_root / "catalogs" / "eval_benchmarks.json")
    doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    hygiene = doc.get("local_roster_hygiene_policy")
    policy = hygiene if isinstance(hygiene, Mapping) else {}
    default_samples = int(policy.get("min_samples_for_advisory") or 3)
    default_pass = float(policy.get("high_pass_keep_floor") or 0.85)
    eff_samples = max(1, int(min_samples)) if min_samples is not None else default_samples
    eff_pass = (
        min(1.0, max(0.0, float(min_pass_rate))) if min_pass_rate is not None else default_pass
    )
    return eff_samples, eff_pass


def _excluded_catalog_and_retired_lineages(workspace_root: Path) -> tuple[set[str], set[str]]:
    lineages: set[str] = set()
    raw_keys: set[str] = set()
    for rel, key, fields in (
        ("models.json", "models", ("upstream_model", "model_lineage")),
        ("models_retired.json", "retired_models", ("upstream_model",)),
    ):
        doc, err = load_catalog_payload(workspace_root / "catalogs" / rel)
        if err is not None or not isinstance(doc, Mapping):
            continue
        for entry in doc.get(key) or ():
            if not isinstance(entry, Mapping):
                continue
            for field in fields:
                if text := str(entry.get(field) or "").strip():
                    raw_keys.add(norm_model_key(text))
                    if lin := normalize_model_lineage(text):
                        lineages.add(lin)
    return lineages, raw_keys


def _aggregate_dossier_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["provider"]).lower(), norm_model_key(str(row["upstream_model"])))
        acc = grouped.setdefault(
            key,
            {
                "provider": row["provider"],
                "upstream_model": row["upstream_model"],
                "canonical_lineage": row["canonical_lineage"],
                "sample_count": 0,
                "weighted_pass": 0.0,
                "last_evaluated_at": None,
            },
        )
        acc["sample_count"] += int(row["sample_count"])
        acc["weighted_pass"] += int(row["sample_count"]) * float(row["pass_rate"])
        obs = row.get("last_evaluated_at")
        if obs and (acc["last_evaluated_at"] is None or str(obs) > str(acc["last_evaluated_at"])):
            acc["last_evaluated_at"] = str(obs)
    return list(grouped.values())


def query_warehouse_graduation_candidates(
    workspace_root: Path,
    *,
    analytics_db_path: Path | str | None = None,
    min_samples: int | None = None,
    min_pass_rate: float | None = None,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Query verified chat-capable uncataloged warehouse candidates meeting graduation floors."""
    eff_samples, eff_pass = resolve_warehouse_graduation_floors(
        workspace_root, min_samples=min_samples, min_pass_rate=min_pass_rate
    )
    db_path = resolve_onboard_warehouse_path(workspace_root, analytics_db_path)
    meta: dict[str, Any] = {
        "warehouse_checked": db_path is not None,
        "analytics_db_path": db_path.as_posix() if db_path is not None else None,
        "min_samples": eff_samples,
        "min_pass_rate": eff_pass,
        "skipped_counts": {"non_chat": 0, "already_cataloged_or_retired": 0, "below_floor": 0},
    }
    if db_path is None:
        return [], meta
    cat_dir = workspace_root / "catalogs"
    excluded_lin, excluded_keys = _excluded_catalog_and_retired_lineages(workspace_root)
    eligible: list[dict[str, Any]] = []
    for item in _aggregate_dossier_rows(_read_dossier_rows(db_path)):
        prov, up, lin = item["provider"], item["upstream_model"], item["canonical_lineage"]
        if classify_model_modality(up, prov, catalogs_dir=cat_dir) != "chat":
            meta["skipped_counts"]["non_chat"] += 1
            continue
        if (lin and lin in excluded_lin) or norm_model_key(up) in excluded_keys:
            meta["skipped_counts"]["already_cataloged_or_retired"] += 1
            continue
        cnt = int(item["sample_count"])
        pass_rate = round(item["weighted_pass"] / cnt, 4) if cnt > 0 else 0.0
        if cnt < eff_samples or pass_rate < eff_pass:
            meta["skipped_counts"]["below_floor"] += 1
            continue
        eligible.append(
            {
                "provider": prov,
                "upstream_model": up,
                "canonical_lineage": lin,
                "sample_count": cnt,
                "pass_rate": pass_rate,
                "last_evaluated_at": item["last_evaluated_at"],
            }
        )
    eligible.sort(
        key=lambda r: (
            -float(r["pass_rate"]),
            -int(r["sample_count"]),
            r["provider"],
            r["upstream_model"],
        )
    )
    return (eligible[: max(1, int(limit))] if limit is not None else eligible), meta


def onboard_models_from_warehouse(  # noqa: PLR0913
    *,
    workspace_root: Path | str = Path("."),
    analytics_db_path: Path | str | None = None,
    min_samples: int | None = None,
    min_pass_rate: float | None = None,
    limit: int | None = None,
    secret_backend: str | None = None,
    apply: bool = False,
    open_pr: bool = False,
    run_command: CommandRunner | None = None,
    gates_runner: GatesRunner | None = None,
    repo: str = DEFAULT_REPO,
    base_branch: str = "main",
    branch_name: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Batch-graduate verified chat-capable warehouse candidates with dry-run, apply, and PR."""
    ws = Path(workspace_root)
    eligible, query_meta = query_warehouse_graduation_candidates(
        ws,
        analytics_db_path=analytics_db_path,
        min_samples=min_samples,
        min_pass_rate=min_pass_rate,
        limit=limit,
    )
    loaded_models, err = load_catalog_payload(ws / "catalogs" / "models.json")
    existing = (
        [dict(e) for e in (loaded_models.get("models") or ()) if isinstance(e, Mapping)]
        if err is None and isinstance(loaded_models, Mapping)
        else []
    )
    preview_rows, staged_docs, errors = (
        stage_batch_candidates(
            ws, eligible, existing_models=existing, secret_backend=secret_backend
        )
        if eligible
        else ([], {}, [])
    )
    written: list[str] = []
    rolled_back = False
    gate_hits: list[str] = []
    pr_result: dict[str, Any] | None = None
    if apply and eligible and not errors:
        written, rolled_back, gate_hits, pr_result = apply_and_maybe_open_pr(
            ws,
            staged_docs,
            preview_rows,
            open_pr=open_pr,
            gates_runner=gates_runner,
            run_command=run_command,
            repo=repo,
            base_branch=base_branch,
            branch_name=branch_name,
            clock=clock,
        )
        errors.extend(f"gate_hit: {hit}" for hit in gate_hits)
    status = "blocked" if errors else ("applied" if written else "dry_run")
    report: dict[str, Any] = {
        "status": status,
        "mode": "from_warehouse",
        "dry_run": status != "applied",
        "catalogs_mutated": bool(written),
        "rolled_back": rolled_back,
        "approval_required": bool(open_pr),
        **query_meta,
        "candidate_count": len(preview_rows),
        "candidates": preview_rows,
        "written_files": written,
        "gate_hits": gate_hits,
        "pr_result": pr_result,
        "errors": errors,
    }
    return dict(redact_payload_values(report, redact_pii=True))


__all__ = [
    "ANALYTICS_DB_PATH_ENV",
    "GatesRunner",
    "lookup_warehouse_eval_priors",
    "onboard_models_from_warehouse",
    "query_warehouse_graduation_candidates",
    "resolve_onboard_warehouse_path",
    "resolve_warehouse_graduation_floors",
]
