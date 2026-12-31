"""Pure-stdlib AST live-wiring contract gate and cross-catalog model reference checks."""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.quota_wiring import (
    validate_single_quota_authority_wiring,
)
from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

_BUILTIN_ROUTER_TARGETS: frozenset[str] = frozenset({"init_handler", "escalate_human"})
_FORBIDDEN_BYPASS_TOKENS: tuple[str, ...] = ("single_pass", "fallback_pass")
_Spec = tuple[str, str, str | None, tuple[str, ...], tuple[str, str, str | None] | None, str]

_LIVE_WIRING_SPECS: tuple[_Spec, ...] = (
    (
        "adapters/quota.py",
        "run_governed_http",
        None,
        (),
        ("execute_governed_http", "quota_engine", "shared_quota_engine"),
        "pass shared_quota_engine() into execute_governed_http",
    ),
    (
        "adapters/quota_parts/admission.py",
        "__init__",
        "TelemetryAdmissionController",
        ("shared_quota_engine",),
        None,
        "default quota_engine to shared_quota_engine()",
    ),
    (
        "adapters/quota_parts/compute_cloud_scoring.py",
        "_apply_quota_engine_signals",
        None,
        ("shared_quota_engine",),
        None,
        "default to shared_quota_engine()",
    ),
    (
        "adapters/quota_engine/compat_bridge.py",
        "handle_drain",
        None,
        ("build_default_drain_job_runner",),
        ("run_drain_session", "job_runner", None),
        "wire build_default_drain_job_runner into run_drain_session",
    ),
    (
        "adapters/quota_parts/compute_cloud_signals.py",
        "merge_empirical_slot_signals",
        None,
        ("resolve_slot_alias_map", "canonicalize_signal_map"),
        None,
        "invoke resolve_slot_alias_map and canonicalize_signal_map",
    ),
    (
        "adapters/onboarding_parts/watchlist_probe.py",
        "_execute_bounded_probe",
        None,
        (),
        ("build_model_request_from_catalog", "secret_ref_override", None),
        "pass secret_ref_override into build_model_request_from_catalog",
    ),
)


def _catalog_exists(base_dir: Path, stem: str) -> bool:
    c = base_dir / "catalogs"
    return (c / f"{stem}.json").is_file() or (c / stem).is_dir()


def _index_models_and_legacy(
    models: Sequence[Mapping[str, Any]],
) -> tuple[set[str], dict[str, str]]:
    active_ids: set[str] = set()
    legacy_map: dict[str, str] = {}
    for entry in models:
        if not (mid := str(entry.get("model_id") or "").strip()):
            continue
        active_ids.add(mid)
        raw_legacy = entry.get("legacy_slot_ids")
        if isinstance(raw_legacy, Sequence) and not isinstance(raw_legacy, str | bytes):
            for item in raw_legacy:
                if (alias := str(item or "").strip()) and alias != mid:
                    legacy_map[alias] = mid
    return active_ids, legacy_map


def _check_ref(
    loc: str,
    ref: str,
    active_ids: set[str],
    legacy_map: Mapping[str, str],
    extra_valid: set[str] | None = None,
) -> str | None:
    if ref in legacy_map:
        return f"{loc}: dangling legacy_slot_id {ref!r} (use {legacy_map[ref]!r})"
    if ref in active_ids or (extra_valid is not None and ref in extra_valid):
        return None
    return f"{loc}: unknown model_id reference {ref!r} absent from catalogs/models"


def _check_list_refs(
    loc: str, raw_items: Any, active_ids: set[str], legacy_map: Mapping[str, str]
) -> list[str]:
    if not isinstance(raw_items, list):
        return []
    errors: list[str] = []
    for item in raw_items:
        target = str(item or "").strip()
        if target and (hit := _check_ref(loc, target, active_ids, legacy_map)):
            errors.append(hit)
    return errors


def _check_one_router(
    router: Mapping[str, Any], active_ids: set[str], legacy_map: Mapping[str, str], extra: set[str]
) -> list[str]:
    errors: list[str] = []
    rid = str(router.get("router_id") or "<router>").strip()
    fb = raw.strip() if isinstance(raw := router.get("default_fallback_target"), str) else ""
    if fb and (
        hit := _check_ref(
            f"catalogs/routers.json ({rid}.default_fallback_target)",
            fb,
            active_ids,
            legacy_map,
            extra,
        )
    ):
        errors.append(hit)
    for rule in router.get("selection_rules") or ():
        if isinstance(rule, Mapping):
            rule_id = str(rule.get("rule_id") or "<rule>").strip()
            loc = f"catalogs/routers.json ({rid}.{rule_id}.target_slots)"
            errors.extend(_check_list_refs(loc, rule.get("target_slots"), active_ids, legacy_map))
    return errors


def _check_routers_refs(
    base_dir: Path, active_ids: set[str], legacy_map: Mapping[str, str]
) -> list[str]:
    if not _catalog_exists(base_dir, "routers"):
        return []
    payload, err = load_catalog_payload(base_dir / "catalogs" / "routers.json")
    if err is not None or not isinstance(payload, Mapping):
        return [err or "unable to load catalogs/routers.json"]
    raw_routers = payload.get("routers")
    if not isinstance(raw_routers, list):
        return ["catalogs/routers.json: missing or invalid 'routers' array"]
    routers = [r for r in raw_routers if isinstance(r, Mapping)]
    extra = ({str(r.get("router_id") or "").strip() for r in routers} | _BUILTIN_ROUTER_TARGETS) - {
        ""
    }
    return [
        err_item
        for router in routers
        for err_item in _check_one_router(router, active_ids, legacy_map, extra)
    ]


def _check_roadmap_refs(
    base_dir: Path, active_ids: set[str], legacy_map: Mapping[str, str]
) -> list[str]:
    if not _catalog_exists(base_dir, "roadmap"):
        return []
    payload, err = load_catalog_payload(base_dir / "catalogs" / "roadmap.json")
    if err is not None or not isinstance(payload, Mapping):
        return [err or "unable to load catalogs/roadmap.json"]
    raw_slices = payload.get("slices")
    if not isinstance(raw_slices, list):
        return ["catalogs/roadmap.json: missing or invalid 'slices' array"]
    errors: list[str] = []
    for sl in raw_slices:
        if isinstance(sl, Mapping):
            sid = str(sl.get("slice_id") or "<slice>").strip()
            errors.extend(
                _check_list_refs(
                    f"catalogs/roadmap.json ({sid}.target_model_slots)",
                    sl.get("target_model_slots"),
                    active_ids,
                    legacy_map,
                )
            )
    return errors


def validate_cross_catalog_model_references(
    base_dir: Path = Path("."),
    *,
    models: Sequence[Mapping[str, Any]] | None = None,
) -> list[str]:
    """Verify fallback_chain, routers.json, and roadmap.json resolve to canonical model IDs."""
    root = Path(base_dir)
    if models is None:
        payload, err = load_catalog_payload(root / "catalogs" / "models.json")
        if err is not None or not isinstance(payload, Mapping):
            return [err or "unable to load catalogs/models.json"]
        raw = payload.get("models")
        if not isinstance(raw, list):
            return ["catalogs/models.json: missing or invalid 'models' array"]
        models = [entry for entry in raw if isinstance(entry, Mapping)]
    active_ids, legacy_map = _index_models_and_legacy(models)
    errors: list[str] = []
    for entry in models:
        mid = str(entry.get("model_id") or "").strip() or "<unknown>"
        errors.extend(
            _check_list_refs(
                f"catalogs/models ({mid}.fallback_chain)",
                entry.get("fallback_chain"),
                active_ids,
                legacy_map,
            )
        )
    errors.extend(_check_routers_refs(root, active_ids, legacy_map))
    errors.extend(_check_roadmap_refs(root, active_ids, legacy_map))
    return errors


def _parse_module(base_dir: Path, rel_path: str) -> tuple[ast.Module | None, str | None]:
    path = base_dir / rel_path
    if not path.is_file():
        return None, f"{rel_path}: required runtime wiring module is absent"
    try:
        return ast.parse(path.read_text(encoding="utf-8")), None
    except (OSError, SyntaxError) as exc:
        return None, f"{rel_path}: unable to parse Python AST ({exc})"


def _find_callable(
    tree: ast.AST, fn_name: str, class_name: str | None = None
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    fn_types = (ast.FunctionDef, ast.AsyncFunctionDef)
    if class_name is None:
        return next(
            (n for n in ast.walk(tree) if isinstance(n, fn_types) and n.name == fn_name), None
        )
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return next(
                (i for i in node.body if isinstance(i, fn_types) and i.name == fn_name), None
            )
    return None


def _call_name(call: ast.Call) -> str:
    fn = call.func
    return fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")


def _calls_target(node: ast.AST, target: str) -> bool:
    return any(isinstance(c, ast.Call) and _call_name(c) == target for c in ast.walk(node))


def _call_has_kw(node: ast.AST, target: str, kw_name: str, nested_call: str | None) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Call) or _call_name(child) != target:
            continue
        for kw in child.keywords:
            if kw.arg != kw_name or (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                continue
            if nested_call is None or _calls_target(kw.value, nested_call):
                return True
    return False


def _forbidden_bypass_names(tree: ast.AST) -> list[str]:
    hits: set[str] = set()
    for node in ast.walk(tree):
        name = (
            node.name
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            else (_call_name(node) if isinstance(node, ast.Call) else "")
        )
        if name and any(tok in name.lower() for tok in _FORBIDDEN_BYPASS_TOKENS):
            hits.add(name)
    return sorted(hits)


def _check_spec(base_dir: Path, spec: _Spec) -> list[str]:
    rel_path, fn_name, class_name, req_calls, kw_spec, detail = spec
    tree, err = _parse_module(base_dir, rel_path)
    if err or tree is None:
        return [err or f"{rel_path}: parse failure"]
    sym = f"{class_name}.{fn_name}" if class_name else fn_name
    msg = f"{rel_path}::{sym} must {detail}"
    node = _find_callable(tree, fn_name, class_name)
    if node is None or any(not _calls_target(node, target) for target in req_calls):
        return [msg]
    return [] if (kw_spec is None or _call_has_kw(node, *kw_spec)) else [msg]


def _check_drain_planner_wiring(base_dir: Path) -> list[str]:
    rel = "adapters/quota_engine/drain/planner.py"
    tree, err = _parse_module(base_dir, rel)
    if err or tree is None:
        return [err or f"{rel}: parse failure"]
    errors: list[str] = []
    if bad := _forbidden_bypass_names(tree):
        errors.append(f"{rel}: single-pass drain bypass present ({bad})")
    ex_fn = _find_callable(tree, "_execute_waves")
    run_fn = _find_callable(tree, "run_drain_session")
    if (
        ex_fn is None
        or not _calls_target(ex_fn, "execute_drain_waves")
        or any(isinstance(n, ast.If | ast.For) for n in ast.walk(ex_fn))
    ):
        errors.append(f"{rel}::_execute_waves must delegate directly to execute_drain_waves")
    if run_fn is None or not (
        _calls_target(run_fn, "_execute_waves") or _calls_target(run_fn, "execute_drain_waves")
    ):
        errors.append(f"{rel}::run_drain_session must invoke multi-wave drain execution")
    return errors


def _check_drain_runner_wiring(base_dir: Path) -> list[str]:
    rel = "adapters/quota_engine/drain/runner.py"
    tree, err = _parse_module(base_dir, rel)
    if err or tree is None:
        return [err or f"{rel}: parse failure"]
    errors: list[str] = []
    if bad := _forbidden_bypass_names(tree):
        errors.append(f"{rel}: single-pass drain bypass present ({bad})")
    ex_fn = _find_callable(tree, "execute_drain_waves")
    mw_fn = _find_callable(tree, "_run_multi_wave")
    if ex_fn is None or not _calls_target(ex_fn, "_run_multi_wave"):
        errors.append(f"{rel}::execute_drain_waves must call _run_multi_wave")
    if mw_fn is None or not any(isinstance(n, ast.While) for n in ast.walk(mw_fn)):
        errors.append(f"{rel}::_run_multi_wave must execute a multi-wave while loop")
    return errors


def validate_live_wiring_contracts(base_dir: Path = Path(".")) -> list[str]:
    """Verify core quota, drain, alias, and watchlist guardrails stay wired via AST inspection."""
    root = Path(base_dir)
    errors = [err for spec in _LIVE_WIRING_SPECS for err in _check_spec(root, spec)]
    errors.extend(_check_drain_planner_wiring(root))
    errors.extend(_check_drain_runner_wiring(root))
    errors.extend(validate_single_quota_authority_wiring(root))
    return errors


__all__ = ["validate_cross_catalog_model_references", "validate_live_wiring_contracts"]
