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
    r"(?:_CAP|_CEILING|_FLOOR|_CONCURRENCY|_COOLDOWN_SECONDS|_TIMEOUT_SECONDS|_RPM|_RPD"
    r"|_SPLIT|_RATIO|_SHARE|_THRESHOLD|_LIMIT|_BUDGET_SECONDS|_PRIORITY)$|(?:_RPM_|_RPD_)"
)
INLINE_CAP_SCOPES: tuple[str, ...] = (
    "adapters/quota_engine/",
    "adapters/quota_parts/",
    "adapters/onboarding_parts/",
    "adapters/eval_parts/",
)
INLINE_CAP_KNOB_RE = re.compile(
    r"(?:^|_)(?:max_concurrency|base_concurrency|default_concurrency|default_max_concurrency"
    r"|concurrency_cap|concurrency_limit|concurrency_ceiling|max_parallel_lanes|parallel_lanes"
    r"|lane_cap|lane_limit|max_lanes|max_workers|worker_cap|worker_limit|worker_pool_cap"
    r"|pool_workers|graduation_min_samples|graduation_min_pass_rate|graduation_pass_floor"
    r"|min_samples_for_advisory|high_pass_keep_floor|min_pass_rate|min_samples"
    r"|weak_pass_rate_ceiling|slow_warm_p50_ms_ceiling|keep_top_n_fast_reliable"
    r"|keep_top_n_[a-z0-9_]+|[a-z0-9_]+_(?:ceiling|floor|threshold))$",
    re.IGNORECASE,
)
_STATIC_RATIO_SPLIT_RE = re.compile(r"^\d+/\d+(?:/\d+)*$")
_STATIC_PREF_LITERALS = frozenset({"cloud_first", "local_first", "prefer_cloud", "prefer_local"})
SAFETY_INVARIANT_MARKER = "safety-invariant:"
_SECURITY_GATES_REL = Path("catalogs/gates/02_security_and_boundaries.json")
_REPO_ROOT = Path(__file__).resolve().parents[4]


def _load_gate_entry(base_dir: Path) -> Mapping[str, Any]:
    for cand in (base_dir / _SECURITY_GATES_REL, _REPO_ROOT / _SECURITY_GATES_REL):
        try:
            doc = json.loads(cand.read_text(encoding="utf-8")) if cand.is_file() else None
        except (OSError, json.JSONDecodeError):
            continue
        for g in (doc.get("gates") if isinstance(doc, Mapping) else None) or ():
            if isinstance(g, Mapping) and g.get("check_id") == "uncataloged_policy_cap_gate":
                return g
    return {}


_GATE_ENTRY = _load_gate_entry(_REPO_ROOT)
_RAW_RATCHET = _GATE_ENTRY.get("static_knob_ratchet_policy")
_RATCHET_DEFAULTS: Mapping[str, Any] = _RAW_RATCHET if isinstance(_RAW_RATCHET, Mapping) else {}
CATALOG_STATIC_KNOB_SUFFIXES: tuple[str, ...] = tuple(
    str(s) for s in (_RATCHET_DEFAULTS.get("knob_key_suffixes") or ())
)
DEFAULT_SAFETY_INVARIANT_KEYS: frozenset[str] = frozenset(
    str(k) for k in (_RATCHET_DEFAULTS.get("safety_invariant_keys") or ())
)
DEFAULT_POLICY_CATALOG_SCOPES: tuple[str, ...] = tuple(
    str(s) for s in (_GATE_ENTRY.get("target_scope") or ()) if str(s).endswith(".json")
)


def _relative_posix(path: Path, base_dir: Path) -> str:
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _is_num(node: ast.AST | None, *, positive_only: bool = False) -> bool:
    if isinstance(node, ast.Constant):
        v = node.value
        if not isinstance(v, int | float) or isinstance(v, bool):
            return False
        return not positive_only or float(v) > 0.0
    if positive_only or not isinstance(node, ast.UnaryOp):
        return False
    return isinstance(node.op, ast.UAdd | ast.USub) and _is_num(node.operand)


def _is_policy_literal(node: ast.AST | None) -> bool:
    if _is_num(node):
        return True
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        t = node.value.strip().lower()
        return bool(_STATIC_RATIO_SPLIT_RE.fullmatch(t) or t in _STATIC_PREF_LITERALS)
    return False


def _has_safety_marker(lines: Sequence[str], lineno: int) -> bool:
    return any(
        0 <= p < len(lines) and SAFETY_INVARIANT_MARKER in lines[p].lower()
        for p in (lineno - 1, lineno - 2)
    )


def _node_str(c: ast.AST) -> str:
    if isinstance(c, ast.Name):
        return c.id
    if isinstance(c, ast.Attribute):
        return c.attr
    return c.value if isinstance(c, ast.Constant) and isinstance(c.value, str) else ""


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
    return [
        (node.lineno, nm, f"literal {vtxt}")
        for t in tgts
        if (nm := _node_str(t)) and INLINE_CAP_KNOB_RE.search(nm)
    ]


def _get_call_default_arg(node: ast.Call) -> ast.AST | None:
    if len(node.args) > 1:
        return node.args[1]
    return next((kw.value for kw in node.keywords if kw.arg == "default"), None)


def _call_or_bool_inline_caps(node: ast.AST) -> list[tuple[int, str, str]]:
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        knob = next(
            (s for c in ast.walk(node) if (s := _node_str(c)) and INLINE_CAP_KNOB_RE.search(s)),
            None,
        )
        if knob and any(_is_num(v, positive_only=True) for v in node.values):
            return [(node.lineno, knob, f"fallback {ast.unparse(node)!r}")]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        key = node.args[0].value
        d_arg = _get_call_default_arg(node)
        if (
            INLINE_CAP_KNOB_RE.search(key)
            and d_arg is not None
            and _is_num(d_arg, positive_only=True)
        ):
            return [(node.lineno, key, f"get-default {ast.unparse(d_arg)}")]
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
            if (key := (lineno, name.lower())) not in seen and not _has_safety_marker(
                lines, lineno
            ):
                seen.add(key)
                findings.append(
                    f"{rel}:{lineno} inline numeric policy cap {detail} for {name!r}; "
                    "derive dynamically from runtime lane/catalog inputs or load from catalogs/"
                )
    return findings


def _scan_module_policy_caps(rel: str, text: str, tree: ast.Module) -> list[str]:
    lines, findings, seen = text.splitlines(), [], set()
    for stmt in tree.body:
        if (
            not isinstance(stmt, ast.Assign | ast.AnnAssign)
            or not _is_policy_literal(stmt.value)
            or _has_safety_marker(lines, stmt.lineno)
        ):
            continue
        for tgt in stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]:
            if isinstance(tgt, ast.Name) and tgt.id.isupper() and POLICY_CAP_NAME_RE.search(tgt.id):
                seen.add((stmt.lineno, tgt.id.lower()))
                findings.append(
                    f"{rel}:{stmt.lineno} uncataloged static policy literal {tgt.id!r}; "
                    "derive from catalogs/telemetry or annotate with '# safety-invariant: <reason>'"
                )
    return [*findings, *_scan_inline_policy_caps(rel, lines, tree, seen)]


def _is_numeric_json_value(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, int | float) or bool(
        isinstance(value, list)
        and value
        and all(isinstance(i, int | float) and not isinstance(i, bool) for i in value)
    )


def _collect_json_knob_keys(payload: Any, suffixes: tuple[str, ...]) -> set[str]:
    if isinstance(payload, Mapping):
        found: set[str] = set()
        for key, value in payload.items():
            if _is_numeric_json_value(value) and any(
                str(key).lower().endswith(s) for s in suffixes
            ):
                found.add(str(key))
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
    raw_sfx, raw_safe = policy.get("knob_key_suffixes"), policy.get("safety_invariant_keys")
    sfx_src = raw_sfx if isinstance(raw_sfx, list) and raw_sfx else CATALOG_STATIC_KNOB_SUFFIXES
    safe_src = raw_safe if isinstance(raw_safe, list) else DEFAULT_SAFETY_INVARIANT_KEYS
    raw_base = policy.get("grandfathered_baseline_count")
    baseline = raw_base if isinstance(raw_base, int) and not isinstance(raw_base, bool) else 0
    return (
        tuple(str(i).strip().lower() for i in sfx_src if str(i).strip()),
        frozenset(str(k).strip() for k in safe_src if str(k).strip()),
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
                f"{rel}: unapproved static catalog knob {key!r}; derive from live telemetry, "
                "retire a grandfathered knob, or document a hard safety invariant"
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
    raw_pol = (
        ratchet_policy
        if isinstance(ratchet_policy, Mapping)
        else _load_gate_entry(root).get("static_knob_ratchet_policy")
    )
    pol: Mapping[str, Any] = raw_pol if isinstance(raw_pol, Mapping) else {}
    suffixes, safety_keys, baseline, gf_map = _normalize_ratchet_policy(pol)
    scopes = tuple(dict.fromkeys([*DEFAULT_POLICY_CATALOG_SCOPES, *gf_map.keys()]))
    cfg = (root, scopes, suffixes, safety_keys, gf_map)
    gf_total = sum(len(keys) for keys in gf_map.values())
    findings = (
        [
            f"static_knob_ratchet_policy: grandfathered key total ({gf_total}) "
            f"exceeds grandfathered_baseline_count ({baseline})"
        ]
        if gf_total > baseline
        else []
    )
    observed: set[tuple[str, str]] = set()
    for json_file in paths:
        findings.extend(_scan_catalog_file(json_file, cfg, observed))
    if len(observed) > baseline:
        findings.append(
            f"static_knob_ratchet_policy: observed catalog knobs ({len(observed)}) "
            f"exceed grandfathered_baseline_count ({baseline})"
        )
    return findings


def uncataloged_policy_cap_check(
    paths: Sequence[Path],
    *,
    base_dir: Path | None = None,
    ratchet_policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Flag uncataloged static policy caps in ``adapters/`` and unapproved catalog knobs."""
    root, findings = (base_dir or Path(".")).resolve(), []
    for cand in (c for c in paths if c.is_file() and c.suffix == ".py"):
        if (rel := _relative_posix(cand, root)).startswith("adapters/"):
            try:
                text = cand.read_text(encoding="utf-8")
                findings.extend(_scan_module_policy_caps(rel, text, ast.parse(text)))
            except (OSError, SyntaxError) as exc:
                findings.append(f"{rel}: unable to parse ({exc})")
    if json_paths := [c for c in paths if c.is_file() and c.suffix == ".json"]:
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
