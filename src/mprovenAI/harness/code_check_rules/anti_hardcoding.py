"""AST and regex anti-hardcoding checks across ``src/``, ``adapters/``, and ``tests/``."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from pathlib import Path

LIVE_MODEL_NAME_PATTERNS: tuple[str, ...] = (
    r"\bqwen[a-z0-9._:-]*\b",
    r"\bmuse-glimmer[a-z0-9._:-]*\b",
    r"\bnemotron[a-z0-9._:-]*\b",
    r"\bgpt-oss[a-z0-9._:-]*\b",
    r"\bgemini-[a-z0-9._:-]*\b",
    r"\bcommand-a[a-z0-9._:-]*\b",
    r"\bglm-[a-z0-9._:-]*\b",
)
LIVE_MODEL_NAME_RE = re.compile("|".join(LIVE_MODEL_NAME_PATTERNS), re.IGNORECASE)
SYNTHETIC_FIXTURE_PREFIXES: tuple[str, ...] = ("_SYNTH_", "synth_", "SYNTH_", "_synth_")
CATALOG_LOADER_NAMES: frozenset[str] = frozenset(
    {
        "_load_catalog",
        "_load_json",
        "audit_catalog_hygiene",
        "benchmark_sweep_cases",
        "discover_catalog_paths",
        "iter_catalog_source_files",
        "list_model_slots_by_capability",
        "list_onboarding_presets",
        "list_secret_backend_options",
        "load_catalog_payload",
        "load_eval_benchmarks",
        "load_failures_catalog",
        "load_gates_catalog",
        "load_harnesses_catalog",
        "load_loop_topologies_catalog",
        "load_model_capabilities_map",
        "load_onboarding_profiles_map",
        "load_roadmap_slices",
        "load_skills_catalog",
        "rank_roadmap_slices",
        "select_next_roadmap_slice",
    }
)
_MIN_ASSERT_EQ_ARGS = 2
_LIVE_CALL_ATTRS: frozenset[str] = frozenset({"get", "keys", "values", "items"})
_LIVE_WRAPPER_NAMES: frozenset[str] = frozenset({"list", "set", "tuple", "sorted"})
_CAPPED_KWARGS: frozenset[str] = frozenset({"max_cases", "limit", "max_items", "top_k"})
_SELF_SUFFIX = "code_check_rules/anti_hardcoding.py"


def _relative_posix(path: Path, base_dir: Path) -> str:
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _has_synthetic_prefix(name: str) -> bool:
    return name.startswith(SYNTHETIC_FIXTURE_PREFIXES)


def _match_live_model_literal(text: str) -> str | None:
    cleaned = text.strip()
    if not cleaned or _has_synthetic_prefix(cleaned):
        return None
    match = LIVE_MODEL_NAME_RE.search(cleaned)
    return match.group(0) if match is not None else None


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    scoped = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if isinstance(node, scoped) and node.body and isinstance(node.body[0], ast.Expr):
            val = node.body[0].value
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                ids.add(id(val))
    return ids


def _scan_harness_regex_patterns(rel: str, text: str, patterns: Sequence[str]) -> list[str]:
    findings: list[str] = []
    for raw_pattern in patterns:
        if not raw_pattern:
            continue
        try:
            if re.search(raw_pattern, text):
                findings.append(f"{rel}: matched hardcoded literal pattern {raw_pattern!r}")
        except re.error as exc:
            findings.append(f"{rel}: invalid regex pattern {raw_pattern!r}: {exc}")
    return findings


def _scan_runtime_module(rel: str, tree: ast.AST) -> list[str]:
    doc_ids = _docstring_node_ids(tree)
    findings: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in doc_ids
            and (matched := _match_live_model_literal(node.value))
        ):
            findings.append(f"{rel}:{node.lineno} hardcoded live model name {matched!r}")
    return findings


def _call_func_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _contains_live_catalog_path(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            val = child.value.replace("\\", "/")
            if "catalogs/" in val or val == "catalogs":
                return True
    return False


def _is_temp_path_arg(node: ast.AST) -> bool:
    markers = ("tmp", "temp", "root", "synth", "fake")
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and any(tok in child.id.lower() for tok in markers):
            return True
    return False


def _is_live_catalog_call(call: ast.Call, live_vars: set[str]) -> bool:
    if any(kw.arg in _CAPPED_KWARGS for kw in call.keywords):
        return False
    name = _call_func_name(call)
    if name in CATALOG_LOADER_NAMES:
        if any(_is_temp_path_arg(arg) for arg in call.args):
            return False
        if not call.args or _contains_live_catalog_path(call):
            return True
        return any(isinstance(arg, ast.Name) and arg.id in live_vars for arg in call.args)
    return name in {"loads", "read_text"} and _contains_live_catalog_path(call)


def _is_id_filtered_comprehension(node: ast.ListComp | ast.SetComp | ast.DictComp) -> bool:
    for gen in node.generators:
        for cond in gen.ifs:
            for sub in ast.walk(cond):
                if isinstance(sub, ast.Compare) and any(isinstance(op, ast.Eq) for op in sub.ops):
                    return True
    return False


def _is_live_catalog_call_expr(node: ast.Call, live_vars: set[str]) -> bool:
    if _is_live_catalog_call(node, live_vars):
        return True
    if isinstance(node.func, ast.Attribute) and node.func.attr in _LIVE_CALL_ATTRS:
        return _is_live_catalog_expr(node.func.value, live_vars)
    if isinstance(node.func, ast.Name) and node.func.id in _LIVE_WRAPPER_NAMES:
        return bool(node.args) and _is_live_catalog_expr(node.args[0], live_vars)
    return False


def _is_live_catalog_expr(node: ast.AST, live_vars: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in live_vars
    if isinstance(node, ast.Subscript):
        return _is_live_catalog_expr(node.value, live_vars)
    if isinstance(node, ast.Call):
        return _is_live_catalog_call_expr(node, live_vars)
    if isinstance(node, ast.ListComp | ast.SetComp | ast.DictComp):
        return not _is_id_filtered_comprehension(node) and any(
            _is_live_catalog_expr(gen.iter, live_vars) for gen in node.generators
        )
    return False


def _target_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple | ast.List):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_target_names(elt))
        return names
    return []


def _extract_len_and_int(left: ast.AST, right: ast.AST) -> tuple[ast.AST, int] | None:
    for first, second in ((left, right), (right, left)):
        if (
            isinstance(first, ast.Call)
            and isinstance(first.func, ast.Name)
            and first.func.id == "len"
            and len(first.args) == 1
            and isinstance(second, ast.Constant)
            and type(second.value) is int
        ):
            return first.args[0], second.value
    return None


def _is_assertion_call(node: ast.Call) -> bool:
    return isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert")


def _literal_children(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.JoinedStr):
        return list(node.values)
    if isinstance(node, ast.List | ast.Tuple | ast.Set):
        return list(node.elts)
    if isinstance(node, ast.Dict):
        return [val for val in node.values if val is not None]
    return []


def _extract_literal_live_model(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _match_live_model_literal(node.value)
    for child in _literal_children(node):
        if matched := _extract_literal_live_model(child):
            return matched
    return None


def _check_assertion_models(
    rel: str, lineno: int, exprs: Sequence[ast.AST], non_synth_vars: dict[str, str]
) -> list[str]:
    hits: list[str] = []
    seen: set[str] = set()
    for expr in exprs:
        for child in ast.walk(expr):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                matched = _match_live_model_literal(child.value)
                if matched and matched not in seen:
                    seen.add(matched)
                    hits.append(
                        f"{rel}:{lineno} hardcoded live model name {matched!r} in assertion "
                        "(use _SYNTH_/synth_ fixture prefix or catalog lookup)"
                    )
            elif isinstance(child, ast.Name) and child.id in non_synth_vars:
                matched = non_synth_vars[child.id]
                if matched not in seen:
                    seen.add(matched)
                    hits.append(
                        f"{rel}:{lineno} hardcoded live model variable {child.id!r} ({matched!r}) "
                        "in assertion (prefix synthetic fixtures with _SYNTH_/synth_)"
                    )
    return hits


def _check_assertion_catalog_count(
    rel: str, node: ast.Call | ast.Assert, live_vars: set[str]
) -> list[str]:
    pair: tuple[ast.AST, int] | None = None
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "assertEqual"
        and len(node.args) >= _MIN_ASSERT_EQ_ARGS
    ):
        pair = _extract_len_and_int(node.args[0], node.args[1])
    elif (
        isinstance(node, ast.Assert)
        and isinstance(node.test, ast.Compare)
        and len(node.test.ops) == 1
        and isinstance(node.test.ops[0], ast.Eq)
        and len(node.test.comparators) == 1
    ):
        pair = _extract_len_and_int(node.test.left, node.test.comparators[0])
    if pair is not None and _is_live_catalog_expr(pair[0], live_vars):
        return [
            f"{rel}:{node.lineno} exact live-catalog count assertion "
            f"(len(...) == {pair[1]}); assert structural or lower-bound invariants instead"
        ]
    return []


def _record_assignment_state(
    stmt: ast.Assign | ast.AnnAssign, live_vars: set[str], non_synth_vars: dict[str, str]
) -> None:
    if stmt.value is None:
        return
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    names = [name for tgt in targets for name in _target_names(tgt)]
    is_live = _is_live_catalog_expr(stmt.value, live_vars)
    model_hit = _extract_literal_live_model(stmt.value) if not is_live else None
    for name in names:
        if is_live:
            live_vars.add(name)
            non_synth_vars.pop(name, None)
        else:
            live_vars.discard(name)
            if model_hit and not _has_synthetic_prefix(name):
                non_synth_vars[name] = model_hit
            else:
                non_synth_vars.pop(name, None)


def _check_stmt_assertions(
    rel: str, stmt: ast.stmt, live_vars: set[str], non_synth_vars: dict[str, str]
) -> list[str]:
    findings: list[str] = []
    if isinstance(stmt, ast.Assert):
        findings.extend(_check_assertion_models(rel, stmt.lineno, [stmt.test], non_synth_vars))
        findings.extend(_check_assertion_catalog_count(rel, stmt, live_vars))
    for child in ast.walk(stmt):
        if isinstance(child, ast.Call) and _is_assertion_call(child):
            findings.extend(_check_assertion_models(rel, child.lineno, child.args, non_synth_vars))
            findings.extend(_check_assertion_catalog_count(rel, child, live_vars))
    return findings


def _nested_stmt_blocks(stmt: ast.stmt) -> list[Sequence[ast.stmt]]:
    blocks: list[Sequence[ast.stmt]] = []
    for body_attr in ("body", "orelse", "finalbody"):
        nested = getattr(stmt, body_attr, None)
        if isinstance(nested, list) and nested and all(isinstance(s, ast.stmt) for s in nested):
            blocks.append(nested)
    if isinstance(stmt, ast.Try):
        blocks.extend(handler.body for handler in stmt.handlers)
    return blocks


def _walk_test_statements(
    rel: str, stmts: Sequence[ast.stmt], live_vars: set[str], non_synth_vars: dict[str, str]
) -> list[str]:
    findings: list[str] = []
    for stmt in stmts:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            findings.extend(
                _walk_test_statements(rel, stmt.body, set(live_vars), dict(non_synth_vars))
            )
            continue
        if isinstance(stmt, ast.Assign | ast.AnnAssign):
            _record_assignment_state(stmt, live_vars, non_synth_vars)
        else:
            findings.extend(_check_stmt_assertions(rel, stmt, live_vars, non_synth_vars))
        for block in _nested_stmt_blocks(stmt):
            findings.extend(_walk_test_statements(rel, block, live_vars, non_synth_vars))
    return findings


def anti_hardcoding_check(
    paths: Sequence[Path],
    *,
    patterns: Sequence[str] = (),
    base_dir: Path | None = None,
) -> list[str]:
    """Audit ``src/``, ``adapters/``, and ``tests/`` for hardcoded models, counts, and literals."""
    root = (base_dir or Path(".")).resolve()
    findings: list[str] = []
    for py_file in paths:
        if not py_file.is_file() or py_file.suffix != ".py":
            continue
        rel = _relative_posix(py_file, root)
        if rel.endswith(_SELF_SUFFIX):
            continue
        try:
            text = py_file.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, SyntaxError) as exc:
            findings.append(f"{rel}: unable to parse ({exc})")
            continue
        if rel.startswith("src/mprovenAI/harness/"):
            findings.extend(_scan_harness_regex_patterns(rel, text, patterns))
        if rel.startswith(("src/", "adapters/")):
            findings.extend(_scan_runtime_module(rel, tree))
        elif rel.startswith("tests/"):
            findings.extend(dict.fromkeys(_walk_test_statements(rel, tree.body, set(), {})))
    return findings
