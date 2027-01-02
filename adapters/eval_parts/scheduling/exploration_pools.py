"""Provider-discovery exploration pools, CLI flag registration, and scoreboard helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contract_parts.lineage import load_roster_hygiene_floors
from adapters.eval_parts.execution.modality import (
    classify_model_modality,
    is_chat_capable_model,
    is_modality_deferred,
    load_modality_eval_harnesses,
    load_non_chat_modality_patterns,
    load_non_chat_model_patterns,
)
from adapters.eval_parts.scheduling.explore_state import (
    DEFAULT_EXPLORE_STATE_PATH,
    EXPLORE_STATE_ENV,
    load_explore_state,
    long_cooling_slot_ids,
    provider_models_from_cache,
    resolve_explore_state_path,
    save_explore_state,
)
from adapters.onboarding_parts.provider_cache import norm_model_key, read_retired_by_provider
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

ONBOARD_PASS_RATE_FLOOR = float(load_roster_hygiene_floors()["high_pass_keep_floor"])

_REPO_ROOT = Path(__file__).resolve().parents[3]

_DEFAULT_BENCHMARKS_PATH = Path("catalogs/eval_benchmarks.json")

_BENCHMARKS_CACHE: dict[str, Mapping[str, Any]] = {}


def default_eval_benchmarks_section(section_key: str) -> Mapping[str, Any]:
    """Load one declarative section from ``catalogs/eval_benchmarks.json``."""
    if "doc" not in _BENCHMARKS_CACHE:
        loaded, err = load_catalog_payload(_REPO_ROOT / _DEFAULT_BENCHMARKS_PATH)
        if err is not None or not isinstance(loaded, Mapping):
            raise ValueError("missing declarative eval_benchmarks.json catalog")
        _BENCHMARKS_CACHE["doc"] = loaded
    sec = _BENCHMARKS_CACHE["doc"].get(section_key)
    if not isinstance(sec, Mapping):
        raise ValueError(f"missing declarative {section_key} in catalogs/eval_benchmarks.json")
    return sec


def load_default_pareto_viability_floor() -> float:
    """Load the strictest declarative suite ``pareto_viability_floor`` from catalogs."""
    default_eval_benchmarks_section("eval_runtime_policy")
    suites = _BENCHMARKS_CACHE["doc"].get("suites")
    floors = [
        float(s["pareto_viability_floor"])
        for s in (suites if isinstance(suites, list) else ())
        if isinstance(s, Mapping)
        and isinstance(s.get("pareto_viability_floor"), int | float)
        and not isinstance(s.get("pareto_viability_floor"), bool)
        and float(s["pareto_viability_floor"]) > 0.0
    ]
    if not floors:
        raise ValueError("missing declarative suite pareto_viability_floor in catalogs")
    return min(floors)


def extract_trajectory_upstream_model(record: Mapping[str, Any]) -> str | None:
    """Extract the upstream model slug from a trajectory record or its provenance."""
    vp = record.get("version_provenance")
    ce = record.get("checker_evaluation")
    vp_m = vp if isinstance(vp, Mapping) else {}
    ce_m = ce if isinstance(ce, Mapping) else {}
    cands = (
        record.get("upstream_model_override"),
        record.get("upstream_model"),
        vp_m.get("upstream_model"),
        ce_m.get("drafter_upstream_model"),
    )
    return next((v.strip() for v in cands if isinstance(v, str) and v.strip()), None)


def extract_trajectory_error_context(
    record: Mapping[str, Any],
) -> tuple[int | None, str | None, str | None, str | None]:
    """Extract ``(http_status, detail, fault_class, explicit_reason)`` from one trajectory."""
    raw_err = record.get("error")
    err: Mapping[str, Any] = raw_err if isinstance(raw_err, Mapping) else {}
    code_cands = (
        record.get("last_http_status"),
        record.get("status_code"),
        record.get("http_status"),
        err.get("status_code"),
    )
    code = next(
        (int(v) for v in code_cands if isinstance(v, int) and not isinstance(v, bool) and v > 0),
        None,
    )
    det_cands = (
        record.get("last_error_reason"),
        record.get("error_detail"),
        err.get("detail"),
        err.get("message"),
    )
    detail = next((v.strip() for v in det_cands if isinstance(v, str) and v.strip()), None)
    fc = str(record.get("fault_class") or err.get("fault_class") or "").strip() or None
    explicit = str(record.get("failure_reason") or err.get("failure_id") or "").strip() or None
    return code, detail, fc, explicit


def format_digest_filter_line(redacted: Mapping[str, Any]) -> str | None:
    """Format active ``--since`` / ``--active-only`` digest filter parameters for scoreboards."""
    flt = redacted.get("filters")
    if not isinstance(flt, Mapping) or not flt:
        return None
    bits: list[str] = []
    if flt.get("since"):
        cut = f" (cutoff {flt['since_utc']})" if flt.get("since_utc") else ""
        ex_old = int(flt.get("excluded_since_runs") or 0)
        bits.append(f"since={flt['since']}{cut}, excluded_old={ex_old}")
    if flt.get("active_only"):
        ex_in = int(flt.get("excluded_inactive_runs") or 0)
        bits.append(f"active_only=True, excluded_inactive={ex_in}")
    return f"Digest filters: {'; '.join(bits)}" if bits else None


def add_eval_exploration_args(
    parser: Any, *, default_split: str, default_max_candidates: int
) -> None:
    """Register rotating provider-discovery exploration flags on an eval_sweep parser."""
    parser.add_argument(
        "--explore-discovered",
        action="store_true",
        help="Sample bounded rotating chat-capable unaccounted models from provider cache.",
    )
    parser.add_argument(
        "--explore-split",
        default=default_split,
        help=(
            f"Dynamic coverage-gap allocation ('auto', default: {default_split}) or manual "
            "established/explore/recovery override (for example '80/15/5')."
        ),
    )
    parser.add_argument(
        "--explore-max-candidates",
        type=int,
        default=default_max_candidates,
        help=f"Max rotating exploration candidates per sweep (default: {default_max_candidates}).",
    )
    parser.add_argument(
        "--max-per-provider",
        type=int,
        default=None,
        help="Optional cap on sampled exploration candidates per provider.",
    )
    parser.add_argument(
        "--provider-cache", default=None, help="Path to provider_models_cache.json."
    )
    parser.add_argument("--explore-state", default=None, help="Path to explore_state.json.")
    parser.add_argument(
        "--clear-retired-model",
        action="append",
        default=[],
        metavar="PROVIDER|UPSTREAM_MODEL",
        help="Explicitly authorize one reappeared retired model for recovery probing (repeatable).",
    )


def extract_eval_explore_kwargs(
    args: Any, *, default_split: str, default_max_candidates: int
) -> dict[str, Any]:
    """Extract optional exploration keyword arguments from parsed CLI args."""
    if not getattr(args, "explore_discovered", False):
        return {}
    raw_cap = getattr(args, "max_per_provider", None)
    raw_cleared = getattr(args, "clear_retired_model", None) or ()
    return {
        "explore_discovered": True,
        "explore_split": str(getattr(args, "explore_split", default_split)),
        "explore_max_candidates": int(
            getattr(args, "explore_max_candidates", default_max_candidates)
        ),
        "explore_max_per_provider": int(raw_cap) if raw_cap is not None else None,
        "provider_cache_path": getattr(args, "provider_cache", None),
        "explore_state_path": getattr(args, "explore_state", None),
        "cleared_retired_models": [str(m).strip() for m in raw_cleared if str(m).strip()],
    }


def _index_exploration_tiers(
    exploration_plan: Mapping[str, Any],
) -> dict[tuple[str, str], tuple[str, str]]:
    return {
        (str(item.get("slot_id") or ""), str(item.get("upstream_model") or "")): (
            str(item.get("tier") or "explore"),
            str(item.get("provider") or ""),
        )
        for key in ("explore_variants", "recovery_variants")
        for item in exploration_plan.get(key) or ()
        if isinstance(item, Mapping)
    }


def _format_candidate_rec(pair: tuple[str, str], tier: str, prov: str, rate: float) -> str:
    label = f"{pair[0]}[{pair[1]}]"
    if tier == "recovery":
        return (
            f"[RECOVERY_READY] {label} ({prov}): {rate:.0%} pass — candidate for "
            "human-approved PR reactivation (catalogs unchanged)."
        )
    return (
        f"[ONBOARD_CANDIDATE] {label} ({prov}): {rate:.0%} pass — candidate for "
        "human-approved PR onboarding into catalogs/models/."
    )


def _run_passed(run: Mapping[str, Any]) -> bool:
    if "benchmark_passed" in run:
        return bool(run.get("benchmark_passed"))
    return run.get("status") == "ok" and run.get("agreement_status") == "agreed"


def build_exploration_recommendations(
    runs: Sequence[Mapping[str, Any]], exploration_plan: Mapping[str, Any] | None
) -> list[str]:
    """Emit redacted scoreboard onboarding/recovery recommendations with zero catalog mutation."""
    if not isinstance(exploration_plan, Mapping) or not exploration_plan.get("enabled"):
        return []
    tier_by_pair = _index_exploration_tiers(exploration_plan)
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for run in runs:
        pair = (str(run.get("base_slot_id") or ""), str(run.get("upstream_model_override") or ""))
        if pair in tier_by_pair:
            grouped.setdefault(pair, []).append(run)
    recs: list[str] = []
    for pair, items in sorted(grouped.items()):
        rate = sum(int(_run_passed(r)) for r in items) / len(items) if items else 0.0
        if rate >= ONBOARD_PASS_RATE_FLOOR:
            tier, prov = tier_by_pair[pair]
            recs.append(_format_candidate_rec(pair, tier, prov, rate))
    return recs


def format_duplicate_alias_line(redacted: Mapping[str, Any]) -> str | None:
    """Format compact skipped duplicate local alias line when aliases were deduplicated."""
    dups = redacted.get("skipped_duplicate_aliases")
    if not isinstance(dups, Sequence) or isinstance(dups, str | bytes) or not dups:
        return None
    dup_desc = ", ".join(
        f"{d.get('slot_id')}->{d.get('kept_slot_id')}"
        for d in dups
        if isinstance(d, Mapping) and d.get("slot_id")
    )
    return f"Skipped duplicate local aliases: {dup_desc}" if dup_desc else None


def _exploration_extra_notes(exp: Mapping[str, Any]) -> list[str]:
    extras: list[str] = []
    if (share := exp.get("discovery_share")) is not None:
        extras.append(f"discovery_share={float(share):.0%}")
    if (zeros := exp.get("zero_sample_targets")) is not None:
        extras.append(f"zero_sample_targets={int(zeros)}")
    if (benched := exp.get("benched_proven_items")) is not None:
        extras.append(f"benched_proven_items={int(benched)}")
    if cooling := exp.get("skipped_cooling_providers"):
        extras.append(f"skipped cooling: {', '.join(str(p) for p in cooling)}")
    by_mod = exp.get("skipped_by_modality")
    if isinstance(by_mod, Mapping) and by_mod:
        parts = [f"{m}={len(v)}" for m, v in sorted(by_mod.items()) if isinstance(v, list) and v]
        if parts:
            extras.append(f"skipped non-chat: {', '.join(parts)}")
    return extras


def format_exploration_line(redacted: Mapping[str, Any]) -> str | None:
    """Format compact exploration rotation summary line for the scoreboard."""
    exp = redacted.get("exploration")
    if not isinstance(exp, Mapping) or not exp.get("enabled"):
        return None
    split = str(exp.get("split") or "auto")
    exp_n = len(exp.get("explore_variants") or ())
    rec_n = len(exp.get("recovery_variants") or ())
    provs = ", ".join(str(p) for p in (exp.get("providers_sampled") or ())) or "none"
    extras = _exploration_extra_notes(exp)
    detail = f"; {'; '.join(extras)}" if extras else ""
    return (
        f"Exploration rotation ({split}): {exp_n} explore, {rec_n} recovery "
        f"(providers: {provs}{detail})"
    )


def parse_step_case_fields(
    step_name: str, variant_prefix: str = "eval_variant_"
) -> tuple[str, str | None, str | None]:
    """Parse ``(case_id, role_id, skill_id)`` from a trajectory ``step_name``."""
    clean = step_name.removeprefix(variant_prefix).strip() or "trajectory_step"
    if clean.startswith("eval_role_") and len(clean) > len("eval_role_"):
        return f"role:{clean[10:]}", clean[10:], None
    if clean.startswith("eval_skill_") and len(clean) > len("eval_skill_"):
        skill_id = clean[11:].replace("_", "-")
        return f"skill:{skill_id}", None, skill_id
    return clean, None, None


def extract_role_and_skill(case_id: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    """Extract normalized ``(role_id, skill_id)`` from a trajectory payload or case ID."""
    role = str(payload.get("role_id") or "").strip()
    if not role and case_id.startswith("role:"):
        role = case_id[5:].strip()
    skill = str(payload.get("skill_id") or "").strip()
    if not skill and isinstance(payload.get("skill_ids"), list) and payload["skill_ids"]:
        skill = str(payload["skill_ids"][0] or "").strip()
    if not skill and case_id.startswith("skill:"):
        skill = case_id[6:].strip()
    return role, skill


def format_slot_with_model(slot_id: str, upstream_model: str | None) -> str:
    """Format ``slot_id (upstream_model)`` without doubling or keeping generic variant tags."""
    clean_slot = slot_id.strip()
    clean_up = upstream_model.strip() if isinstance(upstream_model, str) else ""
    if not clean_up or clean_up == clean_slot or f"[{clean_up}]" in clean_slot:
        return clean_slot
    if clean_slot.endswith("[eval_variant]"):
        return f"{clean_slot[: -len('[eval_variant]')]}[{clean_up}]"
    return f"{clean_slot} ({clean_up})"


def format_issue_detail(reason: str, fault_class: str, last_err: str) -> str:
    """Format concise inline issue context including ``fault_class`` and redacted error detail."""
    bits = [f"top issue: {reason}"]
    if fault_class:
        bits.append(f"fault_class: {fault_class}")
    if last_err and last_err != reason:
        bits.append(f"detail: {last_err}")
    return "; ".join(bits)


def load_reliable_catch_floor() -> float:
    """Load declarative ``task_class_sla_policy.standard.min_pass_rate`` from harnesses catalog."""
    doc, err = load_catalog_payload(_REPO_ROOT / "catalogs/harnesses.json")
    entries = doc.get("harnesses") if err is None and isinstance(doc, Mapping) else ()
    for e in entries if isinstance(entries, list) else ():
        sla = e.get("task_class_sla_policy") if isinstance(e, Mapping) else None
        std = sla.get("standard") if isinstance(sla, Mapping) else None
        if isinstance(std, Mapping) and isinstance(std.get("min_pass_rate"), int | float):
            return float(std["min_pass_rate"])
    raise ValueError("missing declarative task_class_sla_policy.standard.min_pass_rate")


DEFAULT_EXPLORE_ROTATION_STATE_PATH = DEFAULT_EXPLORE_STATE_PATH

EXPLORE_ROTATION_STATE_ENV = EXPLORE_STATE_ENV

resolve_rotation_state_path = resolve_explore_state_path


def load_rotation_cursors(path: Path | None) -> dict[str, int]:
    """Load persisted per-provider exploration cursors."""
    return dict(load_explore_state(path).get("cursors") or {})


def save_rotation_cursors(path: Path | None, cursors: Mapping[str, int]) -> None:
    """Atomically write redacted per-provider rotation cursors outside ``catalogs/``."""
    if path is None:
        return
    existing = load_explore_state(path)
    existing["cursors"] = dict(cursors)
    save_explore_state(path, existing)


def catalog_entries(
    models_catalog: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize a models catalog mapping or list into plain dicts."""
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else list(models_catalog)
    )
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [dict(item) for item in raw if isinstance(item, Mapping)]


def accounted_and_retired_maps(
    entries: Sequence[Mapping[str, Any]], workspace_root: Path
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Collect normalized accounted and retired upstream IDs keyed by provider."""
    retired = read_retired_by_provider(workspace_root / "catalogs" / "models_retired.json")
    accounted: dict[str, set[str]] = {p: set(ids) for p, ids in retired.items()}
    for entry in entries:
        prov = str(entry.get("provider") or "").strip()
        up = str(entry.get("upstream_model") or "").strip()
        if prov and up:
            accounted.setdefault(prov, set()).add(norm_model_key(up))
    return accounted, retired


def _collect_chat_eligible(  # noqa: PLR0913
    discovered: Sequence[str],
    *,
    prov: str,
    blocked: set[tuple[str, str]],
    active_patterns: tuple[str, ...],
    modality_patterns: Mapping[str, str],
    model_metadata_map: Mapping[str, Mapping[str, Any]] | None = None,
    modality_harnesses: Mapping[str, Mapping[str, Any]] | None = None,
    active_harnesses: Sequence[str] | set[str] | frozenset[str] | None = None,
    skipped_by_modality: dict[str, list[str]] | None,
) -> list[str]:
    prov_l, eligible = prov.strip().lower(), []
    for mid in discovered:
        meta = (
            model_metadata_map.get(mid.strip().lower()) or model_metadata_map.get(mid)
            if isinstance(model_metadata_map, Mapping)
            else None
        )
        modality = classify_model_modality(
            mid,
            prov,
            model_metadata=meta,
            modality_patterns=modality_patterns,
            patterns=active_patterns,
        )
        deferred = modality == "invalid" or is_modality_deferred(
            modality, modality_harnesses=modality_harnesses, active_harnesses=active_harnesses
        )
        if modality != "chat" and deferred:
            if skipped_by_modality is not None:
                skipped_by_modality.setdefault(modality, []).append(f"{prov}|{mid}")
            continue
        if (prov_l, mid.strip().lower()) not in blocked:
            eligible.append(mid)
    return eligible


def _filter_provider_candidates(  # noqa: PLR0913
    discovered: Sequence[str],
    *,
    prov: str,
    acct: set[str],
    ret_set: set[str],
    blocked: set[tuple[str, str]],
    cleared_retired: set[tuple[str, str]],
    active_patterns: tuple[str, ...],
    modality_patterns: Mapping[str, str],
    model_metadata_map: Mapping[str, Mapping[str, Any]] | None = None,
    modality_harnesses: Mapping[str, Mapping[str, Any]] | None = None,
    active_harnesses: Sequence[str] | set[str] | frozenset[str] | None = None,
    skipped_by_modality: dict[str, list[str]] | None,
    skipped_retired: list[str] | None,
) -> tuple[list[str], list[str]]:
    eligible = _collect_chat_eligible(
        discovered,
        prov=prov,
        blocked=blocked,
        active_patterns=active_patterns,
        modality_patterns=modality_patterns,
        model_metadata_map=model_metadata_map,
        modality_harnesses=modality_harnesses,
        active_harnesses=active_harnesses,
        skipped_by_modality=skipped_by_modality,
    )
    prov_l = prov.strip().lower()
    unaccounted = [mid for mid in eligible if norm_model_key(mid) not in acct]
    if prov_l == "openrouter":
        unaccounted = [mid for mid in unaccounted if ":free" in mid.lower()] or unaccounted
    recovery: list[str] = []
    for mid in eligible:
        norm_mid = norm_model_key(mid)
        if norm_mid not in ret_set:
            continue
        if (prov_l, norm_mid) in cleared_retired or (
            prov_l,
            mid.strip().lower(),
        ) in cleared_retired:
            recovery.append(mid)
        elif skipped_retired is not None:
            skipped_retired.append(f"{prov}|{mid}")
    return unaccounted, recovery


def build_provider_pools(  # noqa: PLR0913
    base_slot_by_prov: Mapping[str, str],
    cached_by_prov: Mapping[str, list[str]],
    accounted_by_prov: Mapping[str, set[str]],
    retired_by_prov: Mapping[str, set[str]],
    *,
    provider_model_metadata: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    degraded_keys: set[tuple[str, str]] | None = None,
    cleared_retired_keys: set[tuple[str, str]] | None = None,
    non_chat_patterns: Sequence[str] | None = None,
    modality_patterns: Mapping[str, str] | None = None,
    modality_harnesses: Mapping[str, Mapping[str, Any]] | None = None,
    active_harnesses: Sequence[str] | set[str] | frozenset[str] | None = None,
    skipped_by_modality: dict[str, list[str]] | None = None,
    skipped_retired: list[str] | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Build per-provider chat-capable explore and cleared-only recovery pools."""
    explore_pools: dict[str, list[str]] = {}
    recovery_pools: dict[str, list[str]] = {}
    blocked, cleared = degraded_keys or set(), cleared_retired_keys or set()
    active_patterns = (
        tuple(non_chat_patterns)
        if non_chat_patterns is not None
        else load_non_chat_model_patterns()
    )
    active_modalities = (
        dict(modality_patterns)
        if modality_patterns is not None
        else load_non_chat_modality_patterns()
    )
    active_mod_harnesses = (
        modality_harnesses if modality_harnesses is not None else load_modality_eval_harnesses()
    )
    meta_by_prov = provider_model_metadata if isinstance(provider_model_metadata, Mapping) else {}
    for prov in sorted(base_slot_by_prov):
        if not (discovered := cached_by_prov.get(prov, [])):
            continue
        explore_pools[prov], recovery_pools[prov] = _filter_provider_candidates(
            discovered,
            prov=prov,
            acct=accounted_by_prov.get(prov, set()),
            ret_set=retired_by_prov.get(prov, set()),
            blocked=blocked,
            cleared_retired=cleared,
            active_patterns=active_patterns,
            modality_patterns=active_modalities,
            model_metadata_map=meta_by_prov.get(prov),
            modality_harnesses=active_mod_harnesses,
            active_harnesses=active_harnesses,
            skipped_by_modality=skipped_by_modality,
            skipped_retired=skipped_retired,
        )
    return explore_pools, recovery_pools


def _positive_optional_int(value: int | None) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return max(1, value)
    return None


def _advance_provider_cursors(
    pools_by_provider: Mapping[str, list[str]],
    cursors: dict[str, int],
    offsets: Mapping[str, int],
) -> None:
    for prov, used in offsets.items():
        if used > 0 and pools_by_provider[prov]:
            cursors[prov] = (cursors.get(prov, 0) + used) % len(pools_by_provider[prov])


def _effective_provider_cap(
    prov: str, per_prov_cap: int | None, per_provider_caps: Mapping[str, int] | None
) -> int | None:
    specific = (
        _positive_optional_int(per_provider_caps.get(prov))
        if isinstance(per_provider_caps, Mapping)
        else None
    )
    if per_prov_cap is not None and specific is not None:
        return min(per_prov_cap, specific)
    return specific if specific is not None else per_prov_cap


def _sample_one_round(  # noqa: PLR0913, PLR0917
    active: list[str],
    pools_by_provider: Mapping[str, list[str]],
    base_slot_by_provider: Mapping[str, str],
    cursors: Mapping[str, int],
    offsets: dict[str, int],
    selected: list[dict[str, str]],
    *,
    limit: int,
    tier: str,
    per_prov_cap: int | None,
    per_provider_caps: Mapping[str, int] | None = None,
) -> list[str]:
    next_active: list[str] = []
    for prov in active:
        if len(selected) >= limit:
            next_active.append(prov)
            continue
        pool = pools_by_provider[prov]
        idx = (cursors.get(prov, 0) + offsets[prov]) % len(pool)
        offsets[prov] += 1
        selected.append(
            {
                "slot_id": base_slot_by_provider[prov],
                "provider": prov,
                "upstream_model": pool[idx],
                "tier": tier,
            }
        )
        eff_cap = _effective_provider_cap(prov, per_prov_cap, per_provider_caps)
        if offsets[prov] < len(pool) and (eff_cap is None or offsets[prov] < eff_cap):
            next_active.append(prov)
    return next_active


def sample_round_robin(  # noqa: PLR0913
    pools_by_provider: Mapping[str, list[str]],
    base_slot_by_provider: Mapping[str, str],
    cursors: dict[str, int],
    limit: int,
    tier: str,
    *,
    max_per_provider: int | None = None,
    per_provider_caps: Mapping[str, int] | None = None,
    provider_cursor_state: dict[str, int] | None = None,
) -> list[dict[str, str]]:
    """Sample up to ``limit`` candidates rotating fairly across providers and model cursors."""
    selected: list[dict[str, str]] = []
    base_active = [p for p in sorted(pools_by_provider) if pools_by_provider[p]]
    if limit <= 0 or not base_active:
        return selected
    per_prov_cap = _positive_optional_int(max_per_provider)
    start_idx = (
        int(provider_cursor_state.get("provider_cursor", 0)) % len(base_active)
        if isinstance(provider_cursor_state, dict)
        else 0
    )
    active = [*base_active[start_idx:], *base_active[:start_idx]]
    offsets = dict.fromkeys(active, 0)
    while len(selected) < limit and active:
        active = _sample_one_round(
            active,
            pools_by_provider,
            base_slot_by_provider,
            cursors,
            offsets,
            selected,
            limit=limit,
            tier=tier,
            per_prov_cap=per_prov_cap,
            per_provider_caps=per_provider_caps,
        )
    _advance_provider_cursors(pools_by_provider, cursors, offsets)
    if isinstance(provider_cursor_state, dict) and selected:
        sampled_provs = sum(1 for count in offsets.values() if count > 0)
        provider_cursor_state["provider_cursor"] = (start_idx + sampled_provs) % len(base_active)
    return selected


__all__ = [
    "DEFAULT_EXPLORE_ROTATION_STATE_PATH",
    "EXPLORE_ROTATION_STATE_ENV",
    "ONBOARD_PASS_RATE_FLOOR",
    "accounted_and_retired_maps",
    "add_eval_exploration_args",
    "build_exploration_recommendations",
    "build_provider_pools",
    "catalog_entries",
    "classify_model_modality",
    "default_eval_benchmarks_section",
    "extract_eval_explore_kwargs",
    "extract_role_and_skill",
    "extract_trajectory_error_context",
    "extract_trajectory_upstream_model",
    "format_digest_filter_line",
    "format_duplicate_alias_line",
    "format_exploration_line",
    "format_issue_detail",
    "format_slot_with_model",
    "is_chat_capable_model",
    "load_default_pareto_viability_floor",
    "load_modality_eval_harnesses",
    "load_non_chat_modality_patterns",
    "load_non_chat_model_patterns",
    "load_reliable_catch_floor",
    "load_rotation_cursors",
    "long_cooling_slot_ids",
    "parse_step_case_fields",
    "provider_models_from_cache",
    "resolve_rotation_state_path",
    "sample_round_robin",
    "save_rotation_cursors",
]
