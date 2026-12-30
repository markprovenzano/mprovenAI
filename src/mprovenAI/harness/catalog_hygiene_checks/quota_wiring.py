"""Pure-stdlib AST checks enforcing Single Quota Authority, clamping, and drain safety."""

from __future__ import annotations

import ast
from pathlib import Path


def _parse(base_dir: Path, rel: str) -> tuple[ast.Module | None, str | None]:
    path = base_dir / rel
    if not path.is_file():
        return None, f"{rel}: required runtime wiring module is absent"
    try:
        return ast.parse(path.read_text(encoding="utf-8")), None
    except (OSError, SyntaxError) as exc:
        return None, f"{rel}: unable to parse Python AST ({exc})"


def _find_fn(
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


def _call_lines(node: ast.AST, target: str) -> list[int]:
    return sorted(
        c.lineno for c in ast.walk(node) if isinstance(c, ast.Call) and _call_name(c) == target
    )


def _kw_is_none(node: ast.AST, target: str, kw_name: str) -> bool:
    for c in ast.walk(node):
        if isinstance(c, ast.Call) and _call_name(c) == target:
            for kw in c.keywords:
                if (
                    kw.arg == kw_name
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is None
                ):
                    return True
    return False


def _uses_name(node: ast.AST, ident: str) -> bool:
    return any(isinstance(n, ast.Name) and n.id == ident for n in ast.walk(node))


def _uses_str_const(node: ast.AST, value: str) -> bool:
    return any(isinstance(n, ast.Constant) and n.value == value for n in ast.walk(node))


def _catches_exception(node: ast.AST, exc_name: str) -> bool:
    for handler in ast.walk(node):
        if not isinstance(handler, ast.ExceptHandler) or handler.type is None:
            continue
        if isinstance(handler.type, ast.Name) and handler.type.id == exc_name:
            return True
        if isinstance(handler.type, ast.Tuple) and any(
            isinstance(elt, ast.Name) and elt.id == exc_name for elt in handler.type.elts
        ):
            return True
    return False


def _check_shared_governor_memory_only(base_dir: Path) -> list[str]:
    rel = "adapters/quota.py"
    tree, err = _parse(base_dir, rel)
    if err or tree is None:
        return [err or f"{rel}: parse failure"]
    fn = _find_fn(tree, "shared_governor")
    if fn is None:
        return [f"{rel}::shared_governor is missing"]
    errors: list[str] = []
    if _call_lines(fn, "resolve_quota_state_path"):
        errors.append(
            f"{rel}::shared_governor must not call resolve_quota_state_path "
            "(Single Quota Authority retires ledger/quota_state.json persistence)"
        )
    if not _kw_is_none(fn, "QuotaGovernor", "state_path"):
        errors.append(f"{rel}::shared_governor must pass state_path=None to QuotaGovernor")
    return errors


def _check_retired_state_guard(base_dir: Path) -> list[str]:
    rel = "adapters/quota_parts/state.py"
    tree, err = _parse(base_dir, rel)
    if err or tree is None:
        return [err or f"{rel}: parse failure"]
    fn = _find_fn(tree, "persist_governor_state")
    if fn is None or not _uses_name(fn, "DEFAULT_QUOTA_STATE_PATH"):
        return [
            f"{rel}::persist_governor_state must guard against writing DEFAULT_QUOTA_STATE_PATH"
        ]
    return []


def _check_integration_aimd_only(base_dir: Path) -> list[str]:
    rel = "adapters/quota_parts/integration.py"
    tree, err = _parse(base_dir, rel)
    if err or tree is None:
        return [err or f"{rel}: parse failure"]
    rp = _find_fn(tree, "_record_pressure", "_ExchangeScope")
    st = _find_fn(tree, "_store", "_ExchangeScope")
    errors: list[str] = []
    if rp is None or not _uses_str_const(rp, "aimd_only"):
        errors.append(
            f"{rel}::_ExchangeScope._record_pressure must route engine-governed 429s to aimd_only"
        )
    if st is None or not _call_lines(st, "note_aimd_pressure"):
        errors.append(
            f"{rel}::_ExchangeScope._store must delegate aimd_only pressure to note_aimd_pressure"
        )
    return errors


def _check_admission_engine_first(base_dir: Path) -> list[str]:
    rel = "adapters/quota_parts/slot_faults.py"
    tree, err = _parse(base_dir, rel)
    if err or tree is None:
        return [err or f"{rel}: parse failure"]
    fn = _find_fn(tree, "evaluate_cloud_admission_gates")
    if fn is None:
        return [f"{rel}::evaluate_cloud_admission_gates is missing"]
    eng_lines = _call_lines(fn, "check_admission")
    gov_lines = _call_lines(fn, "inspect_cloud_admission")
    if not eng_lines or (gov_lines and eng_lines[0] > gov_lines[0]):
        return [
            f"{rel}::evaluate_cloud_admission_gates must evaluate "
            "quota_engine.check_admission ahead of inspect_cloud_admission"
        ]
    return []


def _check_compute_cloud_bench_authority(base_dir: Path) -> list[str]:
    rel = "adapters/quota_parts/compute_cloud_bench.py"
    tree, err = _parse(base_dir, rel)
    if err or tree is None:
        return [err or f"{rel}: parse failure"]
    fn = _find_fn(tree, "attach_compute_cloud_doctor_report")
    if fn is None:
        return [f"{rel}::attach_compute_cloud_doctor_report is missing"]
    errors: list[str] = []
    if _call_lines(fn, "load_quota_state") or _call_lines(fn, "resolve_quota_state_path"):
        errors.append(
            f"{rel}::attach_compute_cloud_doctor_report must not read retired quota_state.json"
        )
    if not _call_lines(fn, "shared_quota_engine"):
        errors.append(f"{rel}::attach_compute_cloud_doctor_report must wire shared_quota_engine()")
    return errors


def _check_token_clamping_and_drain_safety(base_dir: Path) -> list[str]:
    errors: list[str] = []
    inv_rel = "adapters/transport_parts/invoke_flow.py"
    inv_tree, inv_err = _parse(base_dir, inv_rel)
    if inv_err or inv_tree is None:
        errors.append(inv_err or f"{inv_rel}: parse failure")
    else:
        bp = _find_fn(inv_tree, "build_request_payload")
        if bp is None or not _call_lines(bp, "clamp_outbound_max_tokens"):
            errors.append(
                f"{inv_rel}::build_request_payload must clamp max_tokens via "
                "clamp_outbound_max_tokens"
            )
    dp_rel = "adapters/quota_engine/drain_planner.py"
    dp_tree, dp_err = _parse(base_dir, dp_rel)
    if dp_err or dp_tree is None:
        errors.append(dp_err or f"{dp_rel}: parse failure")
    else:
        rlb = _find_fn(dp_tree, "_resolve_lane_budget")
        if rlb is None or not _call_lines(rlb, "refresh_window") or _call_lines(rlb, "get_window"):
            errors.append(
                f"{dp_rel}::_resolve_lane_budget must refresh expired windows via refresh_window"
            )
    dr_rel = "adapters/quota_engine/drain_runner.py"
    dr_tree, dr_err = _parse(base_dir, dr_rel)
    if dr_err or dr_tree is None:
        errors.append(dr_err or f"{dr_rel}: parse failure")
    else:
        edw = _find_fn(dr_tree, "execute_drain_waves")
        if edw is None or not _catches_exception(edw, "KeyboardInterrupt"):
            errors.append(
                f"{dr_rel}::execute_drain_waves must catch KeyboardInterrupt "
                "to preserve partial metrics"
            )
    return errors


def _check_drain_discovery_mode_wiring(base_dir: Path) -> list[str]:
    rel = "adapters/quota_engine/drain_modes.py"
    tree, err = _parse(base_dir, rel)
    if err or tree is None:
        return [err or f"{rel}: parse failure"]
    errors: list[str] = []
    cal = _find_fn(tree, "_default_calibrate")
    if cal is None or not _call_lines(cal, "run_discovered_calibrate_funnel"):
        errors.append(
            f"{rel}::_default_calibrate must route discovered candidates into "
            "run_discovered_calibrate_funnel"
        )
    vc = _find_fn(tree, "_verified_checker")
    if vc is None or not _uses_str_const(vc, "upstream_model_override"):
        errors.append(
            f"{rel}::_verified_checker must evaluate distinct-family diversity "
            "using upstream_model_override"
        )
    return errors


def validate_single_quota_authority_wiring(base_dir: Path = Path(".")) -> list[str]:
    """Verify Single Quota Authority, learned token clamping, and drain safety via AST."""
    root = Path(base_dir)
    return [
        *_check_shared_governor_memory_only(root),
        *_check_retired_state_guard(root),
        *_check_integration_aimd_only(root),
        *_check_admission_engine_first(root),
        *_check_compute_cloud_bench_authority(root),
        *_check_token_clamping_and_drain_safety(root),
        *_check_drain_discovery_mode_wiring(root),
    ]


__all__ = ["validate_single_quota_authority_wiring"]
