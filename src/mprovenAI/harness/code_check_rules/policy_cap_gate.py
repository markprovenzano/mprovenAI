"""AST and JSON deterministic gate capping static policy knobs across adapters and catalogs."""

from __future__ import annotations

import ast
import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

POLICY_CAP_NAME_RE = re.compile(
    r"(?:_CAP|_CEILING|_CONCURRENCY|_COOLDOWN_SECONDS|_TIMEOUT_SECONDS|_RPM|_RPD"
    r"|_SPLIT|_RATIO|_SHARE|_THRESHOLD|_LIMIT|_BUDGET_SECONDS|_PRIORITY)$"
    r"|(?:_RPM_|_RPD_)"
)
_STATIC_RATIO_SPLIT_RE = re.compile(r"^\d+/\d+(?:/\d+)*$")
_STATIC_PREFERENCE_LITERALS: frozenset[str] = frozenset(
    {"cloud_first", "local_first", "prefer_cloud", "prefer_local"}
)
SAFETY_INVARIANT_MARKER = "safety-invariant:"
CATALOG_STATIC_KNOB_SUFFIXES: tuple[str, ...] = (
    "_seconds",
    "_ms",
    "_threshold",
    "_cap",
    "_streak",
    "_multiplier",
    "_margin",
    "_floor",
    "_ceiling",
)
DEFAULT_SAFETY_INVARIANT_KEYS: frozenset[str] = frozenset(
    {
        "budget_cap_usd",
        "circuit_breaker_threshold",
        "executable_grader_timeout_seconds",
        "latency_budget_ms",
        "loop_detection_threshold",
        "max_adaptive_timeout_seconds",
        "max_cost_usd",
        "max_iterations_cap",
        "max_latency_ms",
        "max_timeout_backoff_seconds",
        "max_wall_clock_seconds",
        "min_adaptive_timeout_seconds",
        "probe_timeout_seconds",
        "timeout_seconds",
    }
)
DEFAULT_POLICY_CATALOG_SCOPES: tuple[str, ...] = (
    "catalogs/resilience.json",
    "catalogs/eval_benchmarks/*.json",
    "catalogs/routers.json",
    "catalogs/harnesses.json",
    "catalogs/loop_topologies.json",
    "catalogs/onboarding_profiles/*.json",
)
_SECURITY_GATES_REL = Path("catalogs/gates/02_security_and_boundaries.json")


def _relative_posix(path: Path, base_dir: Path) -> str:
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _is_numeric_literal(node: ast.AST | None) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, int | float) and not isinstance(node.value, bool)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd | ast.USub):
        return _is_numeric_literal(node.operand)
    return False


def _is_static_policy_string(node: ast.AST | None) -> bool:
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return False
    text = node.value.strip().lower()
    return bool(_STATIC_RATIO_SPLIT_RE.fullmatch(text) or text in _STATIC_PREFERENCE_LITERALS)


def _is_policy_literal(node: ast.AST | None) -> bool:
    return _is_numeric_literal(node) or _is_static_policy_string(node)


def _assignment_names(stmt: ast.stmt) -> tuple[list[str], ast.AST | None]:
    if isinstance(stmt, ast.Assign):
        names = [tgt.id for tgt in stmt.targets if isinstance(tgt, ast.Name)]
        return names, stmt.value
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        return [stmt.target.id], stmt.value
    return [], None


def _has_safety_invariant_marker(lines: Sequence[str], lineno: int) -> bool:
    idx = lineno - 1
    if 0 <= idx < len(lines) and SAFETY_INVARIANT_MARKER in lines[idx].lower():
        return True
    return bool(0 <= idx - 1 < len(lines) and SAFETY_INVARIANT_MARKER in lines[idx - 1].lower())


def _scan_module_policy_caps(rel: str, text: str, tree: ast.Module) -> list[str]:
    lines = text.splitlines()
    findings: list[str] = []
    for stmt in tree.body:
        names, val = _assignment_names(stmt)
        if not names or not _is_policy_literal(val):
            continue
        if _has_safety_invariant_marker(lines, stmt.lineno):
            continue
        for name in names:
            if name.isupper() and POLICY_CAP_NAME_RE.search(name):
                findings.append(
                    f"{rel}:{stmt.lineno} uncataloged static policy literal {name!r}; "
                    "derive from catalogs/telemetry or annotate with '# safety-invariant: <reason>'"
                )
    return findings


def _load_default_ratchet_policy(base_dir: Path) -> dict[str, Any]:
    for candidate in (base_dir / _SECURITY_GATES_REL, Path(".") / _SECURITY_GATES_REL):
        if not candidate.is_file():
            continue
        try:
            doc = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        gates = doc.get("gates") if isinstance(doc, Mapping) else None
        if not isinstance(gates, list):
            continue
        for gate in gates:
            if (
                isinstance(gate, Mapping)
                and gate.get("check_id") == "uncataloged_policy_cap_gate"
                and isinstance(gate.get("static_knob_ratchet_policy"), Mapping)
            ):
                return dict(gate["static_knob_ratchet_policy"])
    return {
        "knob_key_suffixes": list(CATALOG_STATIC_KNOB_SUFFIXES),
        "safety_invariant_keys": sorted(DEFAULT_SAFETY_INVARIANT_KEYS),
        "grandfathered_baseline_count": 0,
        "grandfathered_catalog_keys": {},
    }


def _is_numeric_json_value(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int | float):
        return True
    return bool(
        isinstance(value, list)
        and value
        and all(isinstance(item, int | float) and not isinstance(item, bool) for item in value)
    )


def _collect_json_knob_keys(payload: Any, suffixes: tuple[str, ...]) -> set[str]:
    found: set[str] = set()
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            key_str = str(key)
            key_low = key_str.lower()
            if _is_numeric_json_value(value) and any(key_low.endswith(sfx) for sfx in suffixes):
                found.add(key_str)
            found.update(_collect_json_knob_keys(value, suffixes))
    elif isinstance(payload, list):
        for item in payload:
            found.update(_collect_json_knob_keys(item, suffixes))
    return found


def _match_catalog_scope(rel: str, scopes: Sequence[str]) -> str | None:
    for pattern in scopes:
        if rel == pattern or fnmatch.fnmatch(rel, pattern):
            return pattern
    return None


@dataclass(frozen=True)
class _RatchetContext:
    root: Path
    scopes: tuple[str, ...]
    suffixes: tuple[str, ...]
    safety_keys: frozenset[str]
    gf_map: Mapping[str, set[str]]


def _clean_str_values(raw: Any, fallback: Sequence[str], *, lower: bool = False) -> list[str]:
    source = raw if isinstance(raw, list) and raw else fallback
    cleaned = [str(item).strip() for item in source if str(item).strip()]
    return [item.lower() for item in cleaned] if lower else cleaned


def _normalize_gf_map(raw_gf: Any) -> dict[str, set[str]]:
    if not isinstance(raw_gf, Mapping):
        return {}
    return {
        str(scope).strip(): {str(k).strip() for k in keys if str(k).strip()}
        for scope, keys in raw_gf.items()
        if isinstance(keys, list)
    }


def _normalize_ratchet_policy(
    policy: Mapping[str, Any],
) -> tuple[tuple[str, ...], frozenset[str], int, dict[str, set[str]]]:
    suffixes = tuple(
        _clean_str_values(policy.get("knob_key_suffixes"), CATALOG_STATIC_KNOB_SUFFIXES, lower=True)
    )
    raw_safe = policy.get("safety_invariant_keys")
    safe_src = raw_safe if isinstance(raw_safe, list) else sorted(DEFAULT_SAFETY_INVARIANT_KEYS)
    safety_keys = frozenset(str(k).strip() for k in safe_src if str(k).strip())
    raw_base = policy.get("grandfathered_baseline_count")
    baseline = raw_base if isinstance(raw_base, int) and not isinstance(raw_base, bool) else 0
    return (
        suffixes,
        safety_keys,
        baseline,
        _normalize_gf_map(policy.get("grandfathered_catalog_keys")),
    )


def _scan_catalog_file(
    json_file: Path,
    ctx: _RatchetContext,
    observed_total: set[tuple[str, str]],
) -> list[str]:
    if not json_file.is_file() or json_file.suffix != ".json":
        return []
    rel = _relative_posix(json_file, ctx.root)
    scope = _match_catalog_scope(rel, ctx.scopes)
    if scope is None:
        return []
    try:
        payload = json.loads(json_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{rel}: unable to parse JSON ({exc})"]
    allowed_gf = ctx.gf_map.get(scope, set())
    findings: list[str] = []
    for key in sorted(_collect_json_knob_keys(payload, ctx.suffixes)):
        if key in ctx.safety_keys:
            continue
        observed_total.add((scope, key))
        if key not in allowed_gf:
            findings.append(
                f"{rel}: unapproved static catalog knob {key!r}; derive from live "
                "telemetry/distributions, remove an equal-or-greater count of grandfathered "
                "knobs under static_knob_ratchet_policy, or document as a hard safety invariant"
            )
    return findings


def catalog_static_knob_ratchet_check(
    paths: Sequence[Path],
    *,
    base_dir: Path | None = None,
    ratchet_policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Fail closed on unapproved static numeric routing/cooldown/timeout keys in policy catalogs."""
    root = (base_dir or Path(".")).resolve()
    policy = (
        dict(ratchet_policy)
        if isinstance(ratchet_policy, Mapping)
        else _load_default_ratchet_policy(root)
    )
    suffixes, safety_keys, baseline, gf_map = _normalize_ratchet_policy(policy)
    scopes = tuple(dict.fromkeys([*DEFAULT_POLICY_CATALOG_SCOPES, *gf_map.keys()]))
    ctx = _RatchetContext(root, scopes, suffixes, safety_keys, gf_map)
    findings: list[str] = []
    gf_total = sum(len(keys) for keys in gf_map.values())
    if gf_total > baseline:
        findings.append(
            f"static_knob_ratchet_policy: grandfathered key total ({gf_total}) exceeds "
            f"grandfathered_baseline_count ({baseline}); remove an equal-or-greater count of "
            "grandfathered knobs or document a hard safety invariant"
        )
    observed_total: set[tuple[str, str]] = set()
    for json_file in paths:
        findings.extend(_scan_catalog_file(json_file, ctx, observed_total))
    if len(observed_total) > baseline:
        findings.append(
            f"static_knob_ratchet_policy: observed catalog knobs ({len(observed_total)}) exceed "
            f"grandfathered_baseline_count ({baseline})"
        )
    return findings


def _scan_adapter_py_file(candidate: Path, root: Path) -> list[str]:
    rel = _relative_posix(candidate, root)
    if not rel.startswith("adapters/"):
        return []
    try:
        text = candidate.read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError) as exc:
        return [f"{rel}: unable to parse ({exc})"]
    return _scan_module_policy_caps(rel, text, tree)


def uncataloged_policy_cap_check(
    paths: Sequence[Path],
    *,
    base_dir: Path | None = None,
    ratchet_policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Flag uncataloged static policy caps in ``adapters/`` and unapproved catalog knobs."""
    root = (base_dir or Path(".")).resolve()
    findings: list[str] = []
    json_paths: list[Path] = []
    for candidate in paths:
        if not candidate.is_file():
            continue
        if candidate.suffix == ".json":
            json_paths.append(candidate)
        elif candidate.suffix == ".py":
            findings.extend(_scan_adapter_py_file(candidate, root))
    if json_paths:
        findings.extend(
            catalog_static_knob_ratchet_check(
                json_paths, base_dir=root, ratchet_policy=ratchet_policy
            )
        )
    return findings


__all__ = [
    "CATALOG_STATIC_KNOB_SUFFIXES",
    "DEFAULT_POLICY_CATALOG_SCOPES",
    "DEFAULT_SAFETY_INVARIANT_KEYS",
    "POLICY_CAP_NAME_RE",
    "SAFETY_INVARIANT_MARKER",
    "catalog_static_knob_ratchet_check",
    "uncataloged_policy_cap_check",
]
