"""Pure-stdlib AST repository map builder and deterministic budget renderer.

Operates strictly in memory over ``Mapping[str, str]`` Python source payloads
using stdlib ``ast`` with zero filesystem, subprocess, or network I/O so
``src/mprovenAI/projection/`` stays pure.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from typing import Any

_MAX_DOC_SUMMARY_CHARS = 120
_MAX_IMPORTS_PER_FILE = 12
_MAX_IMPORT_NAMES = 6
_ELLIPSIS = "..."


def _normalize_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _first_doc_line(node: ast.AST) -> str:
    doc = (
        ast.get_docstring(node, clean=True)
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef | ast.ClassDef | ast.Module)
        else None
    )
    if not doc:
        return ""
    for line in doc.splitlines():
        clean = " ".join(line.split())
        if clean:
            if len(clean) <= _MAX_DOC_SUMMARY_CHARS:
                return clean
            return f"{clean[: _MAX_DOC_SUMMARY_CHARS - 3].rstrip()}{_ELLIPSIS}"
    return ""


def _decorator_names(decorators: Sequence[ast.expr]) -> list[str]:
    return [ast.unparse(dec) for dec in decorators]


def _start_line(node: ast.stmt) -> int:
    decorators = getattr(node, "decorator_list", ())
    if decorators:
        return min(int(getattr(d, "lineno", node.lineno)) for d in decorators)
    return int(node.lineno)


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args_text = ast.unparse(node.args)
    ret_text = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"({args_text}){ret_text}"


def _extract_compact_imports(tree: ast.Module) -> list[str]:
    imports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names = ", ".join(alias.name for alias in node.names)
            if names:
                imports.append(f"import {names}")
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * int(node.level or 0)
            mod = f"{prefix}{node.module or ''}"
            names = ", ".join(alias.name for alias in node.names[:_MAX_IMPORT_NAMES])
            suffix = ", ..." if len(node.names) > _MAX_IMPORT_NAMES else ""
            imports.append(f"from {mod} import {names}{suffix}")
        if len(imports) >= _MAX_IMPORTS_PER_FILE:
            break
    return imports


def _string_sequence_literals(value: ast.expr | None) -> list[str]:
    if not isinstance(value, ast.List | ast.Tuple | ast.Set):
        return []
    return [
        elt.value
        for elt in value.elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.strip()
    ]


def _extract_all_exports(tree: ast.Module) -> list[str]:
    exports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if "__all__" in targets:
                exports = _string_sequence_literals(node.value)
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ):
            exports = _string_sequence_literals(node.value)
    return exports


def _summarize_function(
    node: ast.FunctionDef | ast.AsyncFunctionDef, *, class_name: str | None = None
) -> dict[str, Any]:
    qual = f"{class_name}.{node.name}" if class_name else node.name
    return {
        "name": node.name,
        "qualified_name": qual,
        "is_async": isinstance(node, ast.AsyncFunctionDef),
        "signature": _format_signature(node),
        "decorators": _decorator_names(node.decorator_list),
        "doc_summary": _first_doc_line(node),
        "start_line": _start_line(node),
        "end_line": int(node.end_lineno or node.lineno),
    }


def _summarize_class(node: ast.ClassDef) -> dict[str, Any]:
    methods = [
        _summarize_function(child, class_name=node.name)
        for child in node.body
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    return {
        "name": node.name,
        "qualified_name": node.name,
        "bases": [ast.unparse(base) for base in node.bases],
        "decorators": _decorator_names(node.decorator_list),
        "doc_summary": _first_doc_line(node),
        "start_line": _start_line(node),
        "end_line": int(node.end_lineno or node.lineno),
        "methods": methods,
    }


def _summarize_file(path: str, source_text: str) -> dict[str, Any]:
    line_count = len(source_text.splitlines())
    try:
        tree = ast.parse(source_text, filename=path)
    except SyntaxError as exc:
        lineno = exc.lineno if exc.lineno is not None else 1
        msg = (exc.msg or "invalid syntax").strip()
        return {
            "path": path,
            "line_count": line_count,
            "syntax_error": f"line {lineno}: {msg}",
            "imports": [],
            "exports": [],
            "classes": [],
            "functions": [],
        }
    classes = [_summarize_class(n) for n in tree.body if isinstance(n, ast.ClassDef)]
    functions = [
        _summarize_function(n)
        for n in tree.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    return {
        "path": path,
        "line_count": line_count,
        "syntax_error": None,
        "imports": _extract_compact_imports(tree),
        "exports": _extract_all_exports(tree),
        "classes": classes,
        "functions": functions,
    }


def _file_symbol_names(entry: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for fn in entry.get("functions") or ():
        names.add(str(fn["name"]))
        names.add(str(fn["qualified_name"]))
    for cls in entry.get("classes") or ():
        names.add(str(cls["name"]))
        for meth in cls.get("methods") or ():
            names.add(str(meth["name"]))
            names.add(str(meth["qualified_name"]))
    return names


def _rank_file_entry(
    entry: Mapping[str, Any],
    focus_path_index: Mapping[str, int],
    focus_symbol_set: set[str],
) -> tuple[int, int, str]:
    path = str(entry["path"])
    path_pos = focus_path_index.get(path)
    has_symbol = bool(focus_symbol_set and (_file_symbol_names(entry) & focus_symbol_set))
    if path_pos is not None and has_symbol:
        return (0, path_pos, path)
    if path_pos is not None:
        return (1, path_pos, path)
    if has_symbol:
        return (2, 0, path)
    return (3, 0, path)


def _format_fn_line(fn: Mapping[str, Any], *, indent: str = "") -> str:
    prefix = "async def" if fn.get("is_async") else "def"
    decs = fn.get("decorators") or ()
    dec_part = f"[{' '.join(f'@{d}' for d in decs)}] " if decs else ""
    span = f"[L{fn['start_line']}-L{fn['end_line']}]"
    doc = f": {fn['doc_summary']}" if fn.get("doc_summary") else ""
    return f"{indent}{dec_part}{prefix} {fn['qualified_name']}{fn['signature']} {span}{doc}"


def _render_class_lines(cls: Mapping[str, Any]) -> list[str]:
    bases = f"({', '.join(cls['bases'])})" if cls.get("bases") else ""
    span = f"[L{cls['start_line']}-L{cls['end_line']}]"
    doc = f": {cls['doc_summary']}" if cls.get("doc_summary") else ""
    lines = [f"class {cls['name']}{bases} {span}{doc}"]
    lines.extend(_format_fn_line(meth, indent="  ") for meth in cls.get("methods") or ())
    return lines


def _render_file_block(entry: Mapping[str, Any]) -> str:
    path = str(entry["path"])
    if entry.get("syntax_error"):
        return f"# {path} [syntax_error: {entry['syntax_error']}]"
    lines = [f"# {path} [L1-L{max(1, int(entry.get('line_count') or 0))}]"]
    if exports := entry.get("exports") or ():
        lines.append(f"exports: {', '.join(str(x) for x in exports)}")
    if imports := entry.get("imports") or ():
        lines.append(f"imports: {'; '.join(str(x) for x in imports)}")
    for cls in entry.get("classes") or ():
        lines.extend(_render_class_lines(cls))
    lines.extend(_format_fn_line(fn) for fn in entry.get("functions") or ())
    return "\n".join(lines)


def _clip_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_ELLIPSIS):
        return text[:max_chars]
    return f"{text[: max_chars - len(_ELLIPSIS)].rstrip()}{_ELLIPSIS}"


def render_ast_repo_map(repo_map: Mapping[str, Any]) -> str:
    """Render a structured AST repo map deterministically as compact outline text."""
    files = repo_map.get("files")
    entries = (
        [item for item in files if isinstance(item, Mapping)] if isinstance(files, list) else []
    )
    blocks = [_render_file_block(entry) for entry in entries]
    omitted = repo_map.get("omitted_files")
    omitted_count = (
        len(omitted) if isinstance(omitted, Sequence) and not isinstance(omitted, str) else 0
    )
    if omitted_count > 0:
        blocks.append(f"... (+{omitted_count} omitted file(s))")
    rendered = "\n\n".join(blocks)
    raw_cap = repo_map.get("max_chars")
    if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0:
        return _clip_text(rendered, raw_cap)
    return rendered


def _budget_entries(
    ranked: Sequence[dict[str, Any]], max_chars: int | None
) -> tuple[list[dict[str, Any]], list[str]]:
    if max_chars is None:
        return list(ranked), []
    included: list[dict[str, Any]] = []
    omitted: list[str] = []
    used = 0
    for idx, entry in enumerate(ranked):
        block = _render_file_block(entry)
        sep = 2 if included else 0
        remaining_after = len(ranked) - idx - 1
        footer_reserve = (
            len(f"\n\n... (+{remaining_after} omitted file(s))") if remaining_after else 0
        )
        if used + sep + len(block) + footer_reserve <= max_chars:
            included.append(entry)
            used += sep + len(block)
        elif not included:
            included.append(entry)
            omitted.extend(str(item["path"]) for item in ranked[idx + 1 :])
            break
        else:
            omitted.extend(str(item["path"]) for item in ranked[idx:])
            break
    return included, omitted


def _positive_budget(max_chars: int | None) -> int | None:
    if isinstance(max_chars, int) and not isinstance(max_chars, bool) and max_chars > 0:
        return int(max_chars)
    return None


def _normalize_focus(
    focus_paths: Sequence[str], focus_symbols: Sequence[str]
) -> tuple[dict[str, int], list[str]]:
    norm_paths = [_normalize_path(str(p)) for p in focus_paths if str(p).strip()]
    path_index = {path: idx for idx, path in enumerate(dict.fromkeys(norm_paths))}
    clean_symbols = [str(s).strip() for s in focus_symbols if str(s).strip()]
    return path_index, clean_symbols


def build_ast_repo_map(
    sources: Mapping[str, str],
    *,
    max_chars: int | None = None,
    focus_paths: Sequence[str] = (),
    focus_symbols: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a deterministic pure-stdlib AST repository map from in-memory sources."""
    budget = _positive_budget(max_chars)
    focus_path_index, clean_focus_symbols = _normalize_focus(focus_paths, focus_symbols)
    focus_symbol_set = set(clean_focus_symbols)

    normalized_sources = sorted(
        (_normalize_path(str(path)), str(text))
        for path, text in sources.items()
        if str(path).strip()
    )
    summaries = [_summarize_file(path, text) for path, text in normalized_sources]
    ranked = sorted(
        summaries,
        key=lambda item: _rank_file_entry(item, focus_path_index, focus_symbol_set),
    )
    included, omitted = _budget_entries(ranked, budget)
    result: dict[str, Any] = {
        "files": included,
        "total_files": len(ranked),
        "included_files": len(included),
        "omitted_files": omitted,
        "truncated": bool(omitted),
        "max_chars": budget,
        "focus_paths": list(focus_path_index),
        "focus_symbols": clean_focus_symbols,
    }
    rendered = render_ast_repo_map(result)
    if budget is not None and not result["truncated"]:
        full_len = len("\n\n".join(_render_file_block(item) for item in included))
        result["truncated"] = full_len > budget
    result["rendered_chars"] = len(rendered)
    return result


__all__ = ["build_ast_repo_map", "render_ast_repo_map"]
