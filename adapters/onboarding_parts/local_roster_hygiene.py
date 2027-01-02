"""Read-only, data-driven local Ollama roster hygiene advisory from discovery and warehouse."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.contract_parts.lineage import normalize_model_lineage
from adapters.onboarding_parts.local_roster_stats import (
    collect_referenced_local_slots,
    load_feedback_local_stats,
    load_warehouse_local_stats,
    lookup_tag_stats,
    matching_slot_refs,
    resolve_warehouse_path,
)
from adapters.transport import HttpProbeCallable
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_HYGIENE_POLICY_PATH = Path("catalogs/eval_benchmarks.json")
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_hygiene_unit(key: str) -> float:
    return min(1.0, max(0.0, float(_load_default_hygiene_mapping()[key])))


def _default_hygiene_int(key: str, *, lo: int) -> int:
    return max(lo, int(_load_default_hygiene_mapping()[key]))


@dataclass(frozen=True)
class LocalRosterHygienePolicy:
    """Declarative read-only advisory thresholds loaded from ``eval_benchmarks.json``."""

    min_samples_for_advisory: int
    high_pass_keep_floor: float
    weak_pass_rate_ceiling: float = field(
        default_factory=lambda: _default_hygiene_unit("weak_pass_rate_ceiling")
    )
    slow_warm_p50_ms_ceiling: int = field(
        default_factory=lambda: _default_hygiene_int("slow_warm_p50_ms_ceiling", lo=100)
    )
    keep_top_n_fast_reliable: int = field(
        default_factory=lambda: _default_hygiene_int("keep_top_n_fast_reliable", lo=1)
    )


def _cfg_int(raw: Mapping[str, Any], key: str, default: int, lo: int) -> int:
    v = raw.get(key)
    return int(v) if isinstance(v, int) and not isinstance(v, bool) and v >= lo else default


def _cfg_unit(raw: Mapping[str, Any], key: str, default: float) -> float:
    v = raw.get(key)
    if isinstance(v, int | float) and not isinstance(v, bool) and 0.0 <= float(v) <= 1.0:
        return float(v)
    return default


def _load_default_hygiene_mapping() -> Mapping[str, Any]:
    loaded, err = load_catalog_payload(_REPO_ROOT / DEFAULT_HYGIENE_POLICY_PATH)
    raw = (
        loaded.get("local_roster_hygiene_policy")
        if err is None and isinstance(loaded, Mapping)
        else None
    )
    if not isinstance(raw, Mapping):
        raise ValueError("missing declarative local_roster_hygiene_policy in catalogs")
    return raw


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
    fallback = _load_default_hygiene_mapping()
    src = raw if isinstance(raw, Mapping) else fallback
    base_samples = max(1, int(fallback["min_samples_for_advisory"]))
    base_keep = min(1.0, max(0.0, float(fallback["high_pass_keep_floor"])))
    base_weak = min(1.0, max(0.0, float(fallback["weak_pass_rate_ceiling"])))
    base_slow = max(100, int(fallback["slow_warm_p50_ms_ceiling"]))
    base_top_n = max(1, int(fallback["keep_top_n_fast_reliable"]))
    return LocalRosterHygienePolicy(
        min_samples_for_advisory=_cfg_int(src, "min_samples_for_advisory", base_samples, 1),
        high_pass_keep_floor=_cfg_unit(src, "high_pass_keep_floor", base_keep),
        weak_pass_rate_ceiling=_cfg_unit(src, "weak_pass_rate_ceiling", base_weak),
        slow_warm_p50_ms_ceiling=_cfg_int(src, "slow_warm_p50_ms_ceiling", base_slow, 100),
        keep_top_n_fast_reliable=_cfg_int(src, "keep_top_n_fast_reliable", base_top_n, 1),
    )


def _num(val: Any) -> float | None:
    if isinstance(val, int | float) and not isinstance(val, bool):
        return float(val)
    return None


def _classify_sufficient_sample_tag(
    refs: list[str], *, is_high: bool, is_weak: bool, is_slow: bool
) -> tuple[list[str], bool, str, bool]:
    if is_high:
        if not refs:
            return ["onboard_candidate"], False, "onboard_candidate", (not is_slow)
        if is_slow:
            return ["high_accuracy_heavy"], False, "high_accuracy_heavy", False
        return [], False, "referenced", True
    if refs:
        return (
            (["weak_pass_rate"], True, "prune", False)
            if is_weak
            else ([], False, "referenced", False)
        )
    reasons = [
        "unreferenced",
        *(["weak_pass_rate"] if is_weak else []),
        *(["slow_latency"] if is_slow else []),
    ]
    return reasons, True, "prune", (not is_weak and not is_slow)


def _classify_chat_tag(  # noqa: PLR0913
    refs: list[str],
    *,
    samples: int,
    pass_rate: Any,
    warm_ms: Any,
    policy: LocalRosterHygienePolicy,
) -> tuple[list[str], bool, str, bool]:
    pr, lat = _num(pass_rate), _num(warm_ms)
    is_high = pr is not None and pr >= policy.high_pass_keep_floor
    if samples < policy.min_samples_for_advisory:
        if refs:
            return [], False, "referenced", False
        if samples > 0 and is_high:
            return ["onboard_candidate"], False, "onboard_candidate", False
        return ["under_sampled"], False, "under_sampled", False
    return _classify_sufficient_sample_tag(
        refs,
        is_high=is_high,
        is_weak=pr is not None and pr < policy.weak_pass_rate_ceiling,
        is_slow=lat is not None and lat > policy.slow_warm_p50_ms_ceiling,
    )


def _evaluate_tag_row(
    tag: str,
    refs: list[str],
    stats: Mapping[str, Any],
    policy: LocalRosterHygienePolicy,
    *,
    catalogs_dir: Path | None = None,
) -> dict[str, Any]:
    samples = int(stats.get("samples") or 0)
    pass_rate, warm_ms = stats.get("pass_rate"), stats.get("warm_p50_ms")
    from adapters.eval_parts.execution.modality import classify_model_modality  # noqa: PLC0415

    modality = classify_model_modality(tag, catalogs_dir=catalogs_dir)
    if modality not in {"chat", "invalid"}:
        reasons, prune, kind, fast_reliable = [f"utility:{modality}"], False, "utility", False
    else:
        reasons, prune, kind, fast_reliable = _classify_chat_tag(
            refs, samples=samples, pass_rate=pass_rate, warm_ms=warm_ms, policy=policy
        )
    return {
        "tag": tag,
        "canonical_lineage": normalize_model_lineage(tag),
        "modality": modality,
        "referenced_by_slots": refs,
        "samples": samples,
        "pass_rate": pass_rate,
        "warm_p50_ms": warm_ms,
        "stats_source": str(stats.get("source") or "none"),
        "reasons": reasons,
        "prune_candidate": prune,
        "_advisory_kind": kind,
        "_fast_reliable": fast_reliable,
    }


def _format_tag_advisory(row: dict[str, Any], kind: str) -> str:
    pr = f"{float(row['pass_rate']):.0%}" if row["pass_rate"] is not None else "n/a"
    lat = f"{float(row['warm_p50_ms']):.0f}ms" if row["warm_p50_ms"] is not None else "n/a"
    metrics = f"[pass={pr}, n={row['samples']}, warm_p50={lat}]"
    if row["prune_candidate"]:
        why = ", ".join(row["reasons"])
        return (
            f"Prune candidate ({why}): {row['tag']} {metrics} — "
            f"run `ollama rm {row['tag']}` after human review."
        )
    labels = {
        "utility": f"Keep (utility: {row.get('modality', 'non_chat')})",
        "onboard_candidate": "Onboard candidate (passing unreferenced)",
        "under_sampled": "Keep (under-sampled)",
        "high_accuracy_heavy": "Keep (high-accuracy heavy local tag)",
    }
    if prefix := labels.get(kind):
        return f"{prefix}: {row['tag']} {metrics}."
    refs = row["referenced_by_slots"]
    ref_txt = f"referenced by {', '.join(refs)}" if refs else "top fast/reliable local tag"
    return f"Keep ({ref_txt}): {row['tag']} {metrics}."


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
        kind = str(raw.get("_advisory_kind") or "referenced")
        row = {k: v for k, v in raw.items() if not k.startswith("_")}
        if row["tag"] in protected and row["reasons"] == ["unreferenced"]:
            row["prune_candidate"] = False
            row["reasons"] = ["fast_reliable_unreferenced"]
            kind = "fast_reliable"
        row["advisory"] = _format_tag_advisory(row, kind)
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
    from adapters.onboarding_parts.discovery import discover_local_runtime_models  # noqa: PLC0415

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
    ws, cat_dir = Path(workspace_root), Path(workspace_root) / "catalogs"
    cat_models = models_catalog or _load_optional_catalog(cat_dir / "models.json", "models")
    cat_profiles = onboarding_profiles or _load_optional_catalog(
        cat_dir / "onboarding_profiles.json", "profiles"
    )
    pol = policy or load_local_roster_hygiene_policy(cat_dir / "eval_benchmarks.json")
    disc = _resolve_local_discovery(local_discovery, cat_models, cat_profiles, probe_transport)
    db_path = resolve_warehouse_path(ws, analytics_db_path)
    fb_path = (
        Path(routing_feedback_path)
        if routing_feedback_path
        else (ws / "ledger" / "routing_feedback.json")
    )
    refs = collect_referenced_local_slots(cat_models, cat_profiles, disc)
    known_local_ids = {sid for sids in refs.values() for sid in sids}
    wh_stats = load_warehouse_local_stats(db_path)
    fb_stats = load_feedback_local_stats(fb_path, local_slot_ids=known_local_ids)
    cat_root = cat_dir if cat_dir.is_dir() else None
    rows = _finalize_tag_advisories(
        [
            _evaluate_tag_row(
                t,
                (slot_refs := matching_slot_refs(t, refs)),
                lookup_tag_stats(t, wh_stats, fb_stats, slot_ids=slot_refs),
                pol,
                catalogs_dir=cat_root,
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
