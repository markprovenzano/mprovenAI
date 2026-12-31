"""AST and JSON deterministic gate capping static policy knobs across adapters and catalogs."""

from __future__ import annotations

import ast
import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

POLICY_CAP_NAME_RE = re.compile(
    r"(?:_CAP|_CEILING|_CONCURRENCY|_COOLDOWN_SECONDS|_TIMEOUT_SECONDS|_RPM|_RPD"
    r"|_SPLIT|_RATIO|_SHARE|_THRESHOLD|_LIMIT|_BUDGET_SECONDS|_PRIORITY)$|(?:_RPM_|_RPD_)"
)
INLINE_CAP_SCOPES: tuple[str, ...] = (
    "adapters/quota_engine/",
    "adapters/quota_parts/",
    "adapters/onboarding_parts/",
)
INLINE_CAP_KNOB_RE = re.compile(
    r"(?:^|_)(?:max_concurrency|base_concurrency|default_concurrency|default_max_concurrency"
    r"|concurrency_cap|concurrency_limit|concurrency_ceiling|max_parallel_lanes|parallel_lanes"
    r"|lane_cap|lane_limit|max_lanes|max_workers|worker_cap|worker_limit|worker_pool_cap"
    r"|pool_workers|graduation_min_samples|graduation_min_pass_rate|graduation_pass_floor"
    r"|min_samples_for_advisory|high_pass_keep_floor|min_pass_rate|min_samples)$",
    re.IGNORECASE,
)
_STATIC_RATIO_SPLIT_RE = re.compile(r"^\d+/\d+(?:/\d+)*$")
_STATIC_PREF_LITERALS: frozenset[str] = frozenset(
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


def _is_num(node: ast.AST | None, *, positive_only: bool = False) -> bool:
    if isinstance(node, ast.Constant):
        v = node.value
        return (
            isinstance(v, int | float)
            and not isinstance(v, bool)
            and (not positive_only or float(v) > 0.0)
        )
    return (
        not positive_only
        and isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.UAdd | ast.USub)
        and _is_num(node.operand)
    )


def _is_policy_literal(node: ast.AST | None) -> bool:
    if _is_num(node):
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        t = node.value.strip().lower()
        return bool(_STATIC_RATIO_SPLIT_RE.fullmatch(t) or t in _STATIC_PREF_LITERALS)
    return False


def _has_safety_marker(lines: Sequence[str], lineno: int) -> bool:
    i = lineno - 1
    return (0 <= i < len(lines) and SAFETY_INVARIANT_MARKER in lines[i].lower()) or (
        0 <= i - 1 < len(lines) and SAFETY_INVARIANT_MARKER in lines[i - 1].lower()
    )


def _expr_knob_name(node: ast.AST) -> str | None:
    for c in ast.walk(node):
        s = (
            c.id
            if isinstance(c, ast.Name)
            else c.attr
            if isinstance(c, ast.Attribute)
            else c.value
            if isinstance(c, ast.Constant) and isinstance(c.value, str)
            else ""
        )
        if s and INLINE_CAP_KNOB_RE.search(s):
            return s
    return None


def _fn_default_inline_caps(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple[int, str, str]]:
    a = node.args
    pos = list(zip([*a.posonlyargs, *a.args][-len(a.defaults) :], a.defaults, strict=False))
    kw = [(x, d) for x, d in zip(a.kwonlyargs, a.kw_defaults, strict=False) if d is not None]
    return [
        (d.lineno, x.arg, f"default {ast.unparse(d)}")
        for x, d in (*pos, *kw)
        if INLINE_CAP_KNOB_RE.search(x.arg) and _is_num(d, positive_only=True)
    ]


def _assign_inline_caps(node: ast.Assign | ast.AnnAssign) -> list[tuple[int, str, str]]:
    if not _is_num(node.value, positive_only=True):
        return []
    tgts = node.targets if isinstance(node, ast.Assign) else [node.target]
    vtxt = ast.unparse(node.value) if node.value is not None else ""
    hits: list[tuple[int, str, str]] = []
    for t in tgts:
        nm = t.id if isinstance(t, ast.Name) else (t.attr if isinstance(t, ast.Attribute) else "")
        if nm and INLINE_CAP_KNOB_RE.search(nm):
            hits.append((node.lineno, nm, f"literal {vtxt}"))
    return hits


def _call_or_bool_inline_caps(node: ast.AST) -> list[tuple[int, str, str]]:
    if (
        isinstance(node, ast.BoolOp)
        and isinstance(node.op, ast.Or)
        and any(_is_num(v, positive_only=True) for v in node.values)
        and (knob := _expr_knob_name(node))
    ):
        return [(node.lineno, knob, f"fallback {ast.unparse(node)!r}")]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and len(node.args) > 1
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
        and INLINE_CAP_KNOB_RE.search(node.args[0].value)
        and _is_num(node.args[1], positive_only=True)
    ):
        return [(node.lineno, node.args[0].value, f"get-default {ast.unparse(node.args[1])}")]
    return []


def _scan_inline_policy_caps(
    rel: str, lines: Sequence[str], tree: ast.Module, seen: set[tuple[int, str]]
) -> list[str]:
    if not rel.startswith(INLINE_CAP_SCOPES):
        return []
    findings: list[str] = []
    for node in ast.walk(tree):
        hits = (
            _assign_inline_caps(node)
            if isinstance(node, ast.Assign | ast.AnnAssign)
            else _fn_default_inline_caps(node)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            else _call_or_bool_inline_caps(node)
        )
        for lineno, name, detail in hits:
            key = (lineno, name.lower())
            if key not in seen and not _has_safety_marker(lines, lineno):
                seen.add(key)
                findings.append(
                    f"{rel}:{lineno} inline numeric policy cap {detail} for {name!r}; "
                    "derive dynamically from runtime lane/catalog inputs or load from catalogs/"
                )
    return findings


def _scan_module_policy_caps(rel: str, text: str, tree: ast.Module) -> list[str]:
    lines, findings, seen = text.splitlines(), [], set()
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign | ast.AnnAssign):
            continue
        if not _is_policy_literal(stmt.value) or _has_safety_marker(lines, stmt.lineno):
            continue
        tgts = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        for tgt in tgts:
            if isinstance(tgt, ast.Name) and tgt.id.isupper() and POLICY_CAP_NAME_RE.search(tgt.id):
                seen.add((stmt.lineno, tgt.id.lower()))
                findings.append(
                    f"{rel}:{stmt.lineno} uncataloged static policy literal {tgt.id!r}; "
                    "derive from catalogs/telemetry or annotate with '# safety-invariant: <reason>'"
                )
    return [*findings, *_scan_inline_policy_caps(rel, lines, tree, seen)]


def _load_default_ratchet_policy(base_dir: Path) -> dict[str, Any]:
    for cand in (base_dir / _SECURITY_GATES_REL, Path(".") / _SECURITY_GATES_REL):
        try:
            doc = json.loads(cand.read_text(encoding="utf-8")) if cand.is_file() else None
        except (OSError, json.JSONDecodeError):
            continue
        for g in (doc.get("gates") if isinstance(doc, Mapping) else None) or ():
            if (
                isinstance(g, Mapping)
                and g.get("check_id") == "uncataloged_policy_cap_gate"
                and isinstance(g.get("static_knob_ratchet_policy"), Mapping)
            ):
                return dict(g["static_knob_ratchet_policy"])
    return {
        "knob_key_suffixes": list(CATALOG_STATIC_KNOB_SUFFIXES),
        "safety_invariant_keys": sorted(DEFAULT_SAFETY_INVARIANT_KEYS),
        "grandfathered_baseline_count": 0,
        "grandfathered_catalog_keys": {},
    }


def _is_numeric_json_value(value: Any) -> bool:
    return not isinstance(value, bool) and (
        isinstance(value, int | float)
        or bool(
            isinstance(value, list)
            and value
            and all(isinstance(i, int | float) and not isinstance(i, bool) for i in value)
        )
    )


def _collect_json_knob_keys(payload: Any, suffixes: tuple[str, ...]) -> set[str]:
    if isinstance(payload, Mapping):
        found: set[str] = set()
        for key, value in payload.items():
            ks = str(key)
            if _is_numeric_json_value(value) and any(ks.lower().endswith(s) for s in suffixes):
                found.add(ks)
            found.update(_collect_json_knob_keys(value, suffixes))
        return found
    if isinstance(payload, list):
        return {k for item in payload for k in _collect_json_knob_keys(item, suffixes)}
    return set()


def _normalize_gf_map(raw_gf: Any) -> dict[str, set[str]]:
    if not isinstance(raw_gf, Mapping):
        return {}
    return {
        str(sc).strip(): {str(k).strip() for k in ks if str(k).strip()}
        for sc, ks in raw_gf.items()
        if isinstance(ks, list)
    }


def _normalize_ratchet_policy(
    policy: Mapping[str, Any],
) -> tuple[tuple[str, ...], frozenset[str], int, dict[str, set[str]]]:
    raw_sfx = policy.get("knob_key_suffixes")
    sfx_src = raw_sfx if isinstance(raw_sfx, list) and raw_sfx else CATALOG_STATIC_KNOB_SUFFIXES
    suffixes = tuple(str(i).strip().lower() for i in sfx_src if str(i).strip())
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
    cfg: tuple[Path, tuple[str, ...], tuple[str, ...], frozenset[str], Mapping[str, set[str]]],
    observed_total: set[tuple[str, str]],
) -> list[str]:
    root, scopes, suffixes, safety_keys, gf_map = cfg
    rel = _relative_posix(json_file, root)
    scope = next((p for p in scopes if rel == p or fnmatch.fnmatch(rel, p)), None)
    if not json_file.is_file() or json_file.suffix != ".json" or scope is None:
        return []
    try:
        payload = json.loads(json_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{rel}: unable to parse JSON ({exc})"]
    allowed_gf, findings = gf_map.get(scope, set()), []
    for key in sorted(_collect_json_knob_keys(payload, suffixes) - safety_keys):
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
    cfg = (root, scopes, suffixes, safety_keys, gf_map)
    findings = (
        [
            f"static_knob_ratchet_policy: grandfathered key total ({gf_total}) exceeds "
            f"grandfathered_baseline_count ({baseline}); remove an equal-or-greater count of "
            "grandfathered knobs or document a hard safety invariant"
        ]
        if (gf_total := sum(len(keys) for keys in gf_map.values())) > baseline
        else []
    )
    observed_total: set[tuple[str, str]] = set()
    for json_file in paths:
        findings.extend(_scan_catalog_file(json_file, cfg, observed_total))
    if len(observed_total) > baseline:
        findings.append(
            f"static_knob_ratchet_policy: observed catalog knobs ({len(observed_total)}) exceed "
            f"grandfathered_baseline_count ({baseline})"
        )
    return findings


def uncataloged_policy_cap_check(
    paths: Sequence[Path],
    *,
    base_dir: Path | None = None,
    ratchet_policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Flag uncataloged static policy caps in ``adapters/`` and unapproved catalog knobs."""
    root = (base_dir or Path(".")).resolve()
    findings: list[str] = []
    json_paths = [c for c in paths if c.is_file() and c.suffix == ".json"]
    for cand in (c for c in paths if c.is_file() and c.suffix == ".py"):
        if (rel := _relative_posix(cand, root)).startswith("adapters/"):
            try:
                text = cand.read_text(encoding="utf-8")
                findings.extend(_scan_module_policy_caps(rel, text, ast.parse(text)))
            except (OSError, SyntaxError) as exc:
                findings.append(f"{rel}: unable to parse ({exc})")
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
    "INLINE_CAP_KNOB_RE",
    "INLINE_CAP_SCOPES",
    "POLICY_CAP_NAME_RE",
    "SAFETY_INVARIANT_MARKER",
    "catalog_static_knob_ratchet_check",
    "uncataloged_policy_cap_check",
]
