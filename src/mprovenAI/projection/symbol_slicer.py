"""Pure-stdlib AST symbol listing and surgical source slicing.

Extracts exact line-numbered Python symbol snippets (functions, async
functions, classes, and ``ClassName.method_name`` qualified methods) strictly
from in-memory ``str`` inputs with zero filesystem, subprocess, or network I/O.
"""

from __future__ import annotations

import ast
import difflib
from collections.abc import Sequence
from typing import Any

_MAX_DOC_SUMMARY_CHARS = 120
_MAX_SUGGESTIONS = 5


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
            return (
                clean
                if len(clean) <= _MAX_DOC_SUMMARY_CHARS
                else f"{clean[: _MAX_DOC_SUMMARY_CHARS - 3].rstrip()}..."
            )
    return ""


def _symbol_start_line(node: ast.stmt) -> int:
    decorators = getattr(node, "decorator_list", ())
    if decorators:
        return min(int(getattr(d, "lineno", node.lineno)) for d in decorators)
    return int(node.lineno)


def _format_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    args_text = ast.unparse(node.args)
    ret_text = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"({args_text}){ret_text}"


def _build_symbol_record(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    path: str,
    prefix: str = "",
) -> dict[str, Any]:
    qual = f"{prefix}.{node.name}" if prefix else node.name
    if isinstance(node, ast.ClassDef):
        kind = "class"
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        signature = f"({bases})" if bases else ""
    elif isinstance(node, ast.AsyncFunctionDef):
        kind = "async_method" if prefix else "async_function"
        signature = _format_signature(node)
    else:
        kind = "method" if prefix else "function"
        signature = _format_signature(node)
    return {
        "name": node.name,
        "qualified_name": qual,
        "symbol_kind": kind,
        "path": path,
        "start_line": _symbol_start_line(node),
        "end_line": int(node.end_lineno or node.lineno),
        "signature": signature,
        "decorators": [ast.unparse(d) for d in node.decorator_list],
        "doc_summary": _first_doc_line(node),
    }


def _collect_symbols_from_body(
    body: Sequence[ast.stmt], *, path: str, prefix: str = ""
) -> list[dict[str, Any]]:
    symbols: list[dict[str, Any]] = []
    for node in body:
        if isinstance(node, ast.ClassDef):
            symbols.append(_build_symbol_record(node, path=path, prefix=prefix))
            nested_prefix = f"{prefix}.{node.name}" if prefix else node.name
            symbols.extend(_collect_symbols_from_body(node.body, path=path, prefix=nested_prefix))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            symbols.append(_build_symbol_record(node, path=path, prefix=prefix))
    return symbols


def list_file_symbols(source_text: str, *, path: str = "") -> list[dict[str, Any]]:
    """Return ordered symbol metadata entries for one in-memory Python source string."""
    norm_path = _normalize_path(path)
    try:
        tree = ast.parse(source_text, filename=norm_path or "<source>")
    except SyntaxError:
        return []
    return _collect_symbols_from_body(tree.body, path=norm_path)


def _extract_import_block(tree: ast.Module, lines: Sequence[str]) -> tuple[list[str], str]:
    snippets: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        start = max(1, int(node.lineno))
        end = min(len(lines), int(node.end_lineno or node.lineno))
        chunk = "\n".join(lines[start - 1 : end]).strip()
        if chunk:
            snippets.append(chunk)
    return snippets, "\n".join(snippets)


def _suggest_symbols(target: str, available: Sequence[str]) -> list[str]:
    if not available:
        return []
    lowered = target.casefold()
    direct = [
        name
        for name in available
        if lowered in name.casefold() or name.rsplit(".", 1)[-1].casefold() == lowered
    ]
    fuzzy = difflib.get_close_matches(target, list(available), n=_MAX_SUGGESTIONS, cutoff=0.45)
    merged = list(dict.fromkeys([*direct, *fuzzy]))
    if merged:
        return merged[:_MAX_SUGGESTIONS]
    return list(available[:_MAX_SUGGESTIONS])


def _resolve_symbol(symbols: Sequence[dict[str, Any]], target: str) -> dict[str, Any] | None:
    exact = next((sym for sym in symbols if sym["qualified_name"] == target), None)
    if exact is not None:
        return exact
    if "." not in target:
        bare_matches = [sym for sym in symbols if sym["name"] == target]
        if len(bare_matches) == 1:
            return bare_matches[0]
    return None


def _format_numbered_snippet(
    lines: Sequence[str], start_line: int, end_line: int
) -> tuple[str, str]:
    selected = lines[start_line - 1 : end_line]
    raw = "\n".join(selected)
    width = max(4, len(str(end_line)))
    numbered = "\n".join(
        f"{lineno:>{width}}: {line}" for lineno, line in enumerate(selected, start=start_line)
    )
    return numbered, raw


def _missing_symbol_result(  # noqa: PLR0913
    path: str,
    symbol_name: str,
    *,
    error: str,
    imports: list[str] | None = None,
    imports_block: str = "",
    available: list[str] | None = None,
    suggestions: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "found": False,
        "path": path,
        "symbol_name": symbol_name,
        "symbol_kind": None,
        "start_line": None,
        "end_line": None,
        "slice_start_line": None,
        "slice_end_line": None,
        "imports": list(imports or ()),
        "imports_block": imports_block,
        "snippet": "",
        "raw_snippet": "",
        "available_symbols": list(available or ()),
        "suggestions": list(suggestions or ()),
        "error": error,
    }


def _build_found_symbol_result(  # noqa: PLR0913
    norm_path: str,
    match: dict[str, Any],
    lines: Sequence[str],
    context_lines: int,
    *,
    imports: list[str],
    imports_block: str,
    available: list[str],
) -> dict[str, Any]:
    pad = (
        max(0, int(context_lines))
        if isinstance(context_lines, int) and not isinstance(context_lines, bool)
        else 0
    )
    slice_start = max(1, int(match["start_line"]) - pad)
    slice_end = min(len(lines), int(match["end_line"]) + pad)
    numbered, raw_snippet = _format_numbered_snippet(lines, slice_start, slice_end)
    return {
        "found": True,
        "path": norm_path,
        "symbol_name": match["qualified_name"],
        "symbol_kind": match["symbol_kind"],
        "start_line": match["start_line"],
        "end_line": match["end_line"],
        "slice_start_line": slice_start,
        "slice_end_line": slice_end,
        "signature": match["signature"],
        "decorators": match["decorators"],
        "doc_summary": match["doc_summary"],
        "imports": imports,
        "imports_block": imports_block,
        "snippet": numbered,
        "raw_snippet": raw_snippet,
        "available_symbols": available,
        "suggestions": [],
        "error": None,
    }


def read_symbol(
    source_text: str,
    symbol_name: str,
    *,
    path: str = "",
    include_imports: bool = True,
    context_lines: int = 0,
) -> dict[str, Any]:
    """Slice one named Python symbol from ``source_text`` with exact line numbers."""
    norm_path = _normalize_path(path)
    target = symbol_name.strip()
    lines = source_text.splitlines()
    try:
        tree = ast.parse(source_text, filename=norm_path or "<source>")
    except SyntaxError as exc:
        lineno = exc.lineno if exc.lineno is not None else 1
        msg = (exc.msg or "invalid syntax").strip()
        return _missing_symbol_result(
            norm_path, target, error=f"syntax_error: line {lineno}: {msg}"
        )

    symbols = _collect_symbols_from_body(tree.body, path=norm_path)
    available = [str(sym["qualified_name"]) for sym in symbols]
    imports, imports_block = _extract_import_block(tree, lines) if include_imports else ([], "")
    match = _resolve_symbol(symbols, target) if target else None
    if match is None:
        return _missing_symbol_result(
            norm_path,
            target,
            error=f"Symbol {target!r} is absent from {norm_path or '<source>'}.",
            imports=imports,
            imports_block=imports_block,
            available=available,
            suggestions=_suggest_symbols(target, available),
        )
    return _build_found_symbol_result(
        norm_path,
        match,
        lines,
        context_lines,
        imports=imports,
        imports_block=imports_block,
        available=available,
    )


__all__ = ["list_file_symbols", "read_symbol"]
