"""Read-only, data-driven local Ollama roster hygiene advisory from discovery and warehouse."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import (
    is_local_runtime_host,
    normalize_model_lineage,
)
from adapters.onboarding_parts.local_roster_stats import (
    load_feedback_local_stats,
    load_warehouse_local_stats,
    lookup_tag_stats,
    resolve_warehouse_path,
)
from adapters.onboarding_parts.slots import match_local_model_tag
from adapters.transport import HttpProbeCallable
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_HYGIENE_POLICY_PATH = Path("catalogs/eval_benchmarks.json")


@dataclass(frozen=True)
class LocalRosterHygienePolicy:
    """Declarative read-only advisory thresholds loaded from ``eval_benchmarks.json``."""

    min_samples_for_advisory: int = 3
    weak_pass_rate_ceiling: float = 0.65
    slow_warm_p50_ms_ceiling: int = 12000
    keep_top_n_fast_reliable: int = 2


def _cfg_int(raw: Mapping[str, Any], key: str, default: int, lo: int) -> int:
    v = raw.get(key)
    return int(v) if isinstance(v, int) and not isinstance(v, bool) and v >= lo else default


def _cfg_unit(raw: Mapping[str, Any], key: str, default: float) -> float:
    v = raw.get(key)
    if isinstance(v, int | float) and not isinstance(v, bool) and 0.0 <= float(v) <= 1.0:
        return float(v)
    return default


def load_local_roster_hygiene_policy(
    path: Path = DEFAULT_HYGIENE_POLICY_PATH,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> LocalRosterHygienePolicy:
    """Load declarative ``local_roster_hygiene_policy`` from catalogs."""
    doc = catalog
    if doc is None:
        loaded, err = load_catalog_payload(path)
        doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    raw = doc.get("local_roster_hygiene_policy") if isinstance(doc, Mapping) else None
    if not isinstance(raw, Mapping):
        return LocalRosterHygienePolicy()
    return LocalRosterHygienePolicy(
        min_samples_for_advisory=_cfg_int(raw, "min_samples_for_advisory", 3, 1),
        weak_pass_rate_ceiling=_cfg_unit(raw, "weak_pass_rate_ceiling", 0.65),
        slow_warm_p50_ms_ceiling=_cfg_int(raw, "slow_warm_p50_ms_ceiling", 12000, 100),
        keep_top_n_fast_reliable=_cfg_int(raw, "keep_top_n_fast_reliable", 2, 1),
    )


def _collect_referenced_local_slots(
    models_catalog: Mapping[str, Any], onboarding_profiles: Mapping[str, Any]
) -> dict[str, list[str]]:
    refs: dict[str, list[str]] = {}
    default_ups = {
        str(p.get("entity_id") or "").strip(): str(p.get("default_upstream_model") or "").strip()
        for p in (onboarding_profiles.get("profiles") or ())
        if isinstance(p, Mapping)
        and str(p.get("entity_catalog") or "") == "models.json"
        and str(p.get("entity_id") or "").strip()
        and str(p.get("default_upstream_model") or "").strip()
    }
    for entry in models_catalog.get("models") or ():
        if not isinstance(entry, Mapping) or str(entry.get("status") or "").lower() == "paused":
            continue
        sid = str(entry.get("model_id") or "").strip()
        if not sid or not is_local_runtime_host(
            str(entry.get("provider") or ""),
            slot_id=sid,
            endpoint_url=str(entry.get("endpoint_url") or "") or None,
        ):
            continue
        for raw_tag in (entry.get("upstream_model"), default_ups.get(sid)):
            if isinstance(raw_tag, str) and raw_tag.strip():
                bucket = refs.setdefault(raw_tag.strip().lower(), [])
                if sid not in bucket:
                    bucket.append(sid)
    return refs


def _matching_slot_refs(tag: str, refs_by_tag: Mapping[str, list[str]]) -> list[str]:
    slots: list[str] = []
    lineage = normalize_model_lineage(tag)
    for ref_tag, ref_slots in refs_by_tag.items():
        if match_local_model_tag(tag, [ref_tag]) is not None or (
            lineage and normalize_model_lineage(ref_tag) == lineage
        ):
            slots.extend(sid for sid in ref_slots if sid not in slots)
    return sorted(slots)


def _evaluate_tag_row(
    tag: str, refs: list[str], stats: Mapping[str, Any], policy: LocalRosterHygienePolicy
) -> dict[str, Any]:
    samples = int(stats.get("samples") or 0)
    pass_rate, warm_ms = stats.get("pass_rate"), stats.get("warm_p50_ms")
    reasons: list[str] = ["unreferenced"] if not refs else []
    has_enough = samples >= policy.min_samples_for_advisory
    if (
        has_enough
        and isinstance(pass_rate, int | float)
        and pass_rate < policy.weak_pass_rate_ceiling
    ):
        reasons.append("weak_pass_rate")
    if (
        has_enough
        and isinstance(warm_ms, int | float)
        and warm_ms > policy.slow_warm_p50_ms_ceiling
    ):
        reasons.append("slow_latency")
    fast_reliable = (
        has_enough
        and isinstance(pass_rate, int | float)
        and pass_rate >= policy.weak_pass_rate_ceiling
        and (warm_ms is None or float(warm_ms) <= policy.slow_warm_p50_ms_ceiling)
    )
    return {
        "tag": tag,
        "canonical_lineage": normalize_model_lineage(tag),
        "referenced_by_slots": refs,
        "samples": samples,
        "pass_rate": pass_rate,
        "warm_p50_ms": warm_ms,
        "stats_source": str(stats.get("source") or "none"),
        "reasons": reasons,
        "prune_candidate": bool(reasons),
        "_fast_reliable": fast_reliable,
    }


def _format_tag_advisory(row: dict[str, Any]) -> str:
    pr = f"{float(row['pass_rate']):.0%}" if row["pass_rate"] is not None else "n/a"
    lat = f"{float(row['warm_p50_ms']):.0f}ms" if row["warm_p50_ms"] is not None else "n/a"
    if row["prune_candidate"]:
        why = ", ".join(row["reasons"])
        return (
            f"Prune candidate ({why}): {row['tag']} [pass={pr}, n={row['samples']}, "
            f"warm_p50={lat}] — run `ollama rm {row['tag']}` after human review."
        )
    refs = row["referenced_by_slots"]
    ref_txt = f"referenced by {', '.join(refs)}" if refs else "top fast/reliable local tag"
    return f"Keep ({ref_txt}): {row['tag']} [pass={pr}, n={row['samples']}, warm_p50={lat}]."


def _finalize_tag_advisories(
    rows: list[dict[str, Any]], policy: LocalRosterHygienePolicy
) -> list[dict[str, Any]]:
    fast_rows = [r for r in rows if r["_fast_reliable"]]
    fast_rows.sort(
        key=lambda r: (
            -float(r["pass_rate"] or 0.0),
            float(r["warm_p50_ms"]) if r["warm_p50_ms"] is not None else 1e9,
            r["tag"],
        )
    )
    protected = {r["tag"] for r in fast_rows[: policy.keep_top_n_fast_reliable]}
    out: list[dict[str, Any]] = []
    for raw in rows:
        row = {k: v for k, v in raw.items() if not k.startswith("_")}
        if row["tag"] in protected and row["reasons"] == ["unreferenced"]:
            row["prune_candidate"] = False
            row["reasons"] = ["fast_reliable_unreferenced"]
        row["advisory"] = _format_tag_advisory(row)
        out.append(row)
    return out


def _load_optional_catalog(path: Path, default_key: str) -> Mapping[str, Any]:
    loaded, err = load_catalog_payload(path)
    return loaded if err is None and isinstance(loaded, Mapping) else {default_key: []}


def _resolve_local_discovery(
    local_discovery: Mapping[str, Any] | None,
    cat_models: Mapping[str, Any],
    cat_profiles: Mapping[str, Any],
    probe_transport: HttpProbeCallable | None,
) -> dict[str, Any]:
    if isinstance(local_discovery, Mapping):
        return dict(local_discovery)
    from adapters.onboarding_parts.discovery import (  # noqa: PLC0415
        discover_local_runtime_models,
    )

    return discover_local_runtime_models(
        cat_models, onboarding_profiles=cat_profiles, probe_transport=probe_transport
    )


def _discovered_tags_sorted(disc: Mapping[str, Any]) -> list[str]:
    return sorted(
        dict.fromkeys(
            str(t).strip() for t in (disc.get("discovered_models") or ()) if str(t).strip()
        )
    )


def _build_hygiene_report(
    disc: Mapping[str, Any], db_path: Path | None, rows: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "read_only": True,
        "ollama_mutated": False,
        "catalogs_mutated": False,
        "local_runtime_reachable": bool(disc.get("any_reachable")),
        "warehouse_source": str(db_path) if db_path is not None else None,
        "discovered_tags": [r["tag"] for r in rows],
        "prune_candidates": [r["tag"] for r in rows if r["prune_candidate"]],
        "keep_tags": [r["tag"] for r in rows if not r["prune_candidate"]],
        "tags": rows,
    }


def inspect_local_ollama_roster_hygiene(  # noqa: PLR0913
    workspace_root: Path = Path("."),
    *,
    models_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | None = None,
    local_discovery: Mapping[str, Any] | None = None,
    analytics_db_path: Path | str | None = None,
    routing_feedback_path: Path | str | None = None,
    probe_transport: HttpProbeCallable | None = None,
    policy: LocalRosterHygienePolicy | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only local Ollama roster hygiene advisory without mutating state."""
    ws = Path(workspace_root)
    cat_models = models_catalog or _load_optional_catalog(ws / "catalogs" / "models.json", "models")
    cat_profiles = onboarding_profiles or _load_optional_catalog(
        ws / "catalogs" / "onboarding_profiles.json", "profiles"
    )
    pol = policy or load_local_roster_hygiene_policy(ws / "catalogs" / "eval_benchmarks.json")
    disc = _resolve_local_discovery(local_discovery, cat_models, cat_profiles, probe_transport)
    db_path = resolve_warehouse_path(ws, analytics_db_path)
    fb_path = (
        Path(routing_feedback_path)
        if routing_feedback_path
        else (ws / "ledger" / "routing_feedback.json")
    )
    wh_stats, fb_stats = load_warehouse_local_stats(db_path), load_feedback_local_stats(fb_path)
    refs = _collect_referenced_local_slots(cat_models, cat_profiles)
    rows = _finalize_tag_advisories(
        [
            _evaluate_tag_row(
                t, _matching_slot_refs(t, refs), lookup_tag_stats(t, wh_stats, fb_stats), pol
            )
            for t in _discovered_tags_sorted(disc)
        ],
        pol,
    )
    return _build_hygiene_report(disc, db_path, rows)


def format_local_roster_hygiene_lines(advisory: Any) -> list[str]:
    """Render concise read-only local Ollama roster hygiene lines for ``maintain``."""
    if not isinstance(advisory, Mapping):
        return []
    tags = advisory.get("tags")
    if not isinstance(tags, Sequence) or isinstance(tags, str | bytes) or not tags:
        msg = (
            "local runtime offline (0 tags)."
            if not advisory.get("local_runtime_reachable")
            else "0 discovered local tags."
        )
        return [f"Local Ollama roster hygiene (read-only): {msg}"]
    prunes = advisory.get("prune_candidates") or []
    lines = [
        f"Local Ollama roster hygiene (read-only): {len(tags)} tag(s), "
        f"{len(prunes)} prune candidate(s)."
    ]
    for row in tags:
        if isinstance(row, Mapping) and (txt := str(row.get("advisory") or "").strip()):
            lines.append(f"  - {txt}")
    return lines


__all__ = [
    "DEFAULT_HYGIENE_POLICY_PATH",
    "LocalRosterHygienePolicy",
    "format_local_roster_hygiene_lines",
    "inspect_local_ollama_roster_hygiene",
    "load_local_roster_hygiene_policy",
]
