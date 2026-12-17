"""Ground explicit tool, file-read, search, and symbol claims in sandboxed receipts."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

_PATH = (
    r"[`'\"]?((?:[A-Za-z0-9_.@-]+[\\/])*"
    r"[A-Za-z_][A-Za-z0-9_.@-]*\.[A-Za-z][A-Za-z0-9]{0,7})[`'\"]?"
)
_READ_RE = re.compile(rf"(?i)\b(?:read|inspected|opened|viewed)\s+(?:the\s+)?(?:file\s+)?{_PATH}")
_TOOL_RE = re.compile(r"(?i)\b(?:called|invoked)\s+tool\s+([a-z0-9][a-z0-9_-]*)")
_SEARCH_RE = re.compile(
    r"(?i)\bsearched\s+for\s+[`'\"]?([A-Za-z_](?:[A-Za-z0-9_-]|\.(?=[A-Za-z0-9]))*)"
)
_SYMBOL_RE = re.compile(r"(?i)\bverified\s+symbol\s+[`'\"]?([A-Za-z_][A-Za-z0-9_]*)")


def _receipts(verification: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = verification.get("tool_receipts")
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _norm(path: str) -> str:
    text = path.strip().strip("`'\"").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _finding(claim: str, detail: str) -> dict[str, str]:
    return {"kind": "tool", "claim": claim[:180], "detail": detail[:240]}


def tool_tests_passed(verification: Mapping[str, Any]) -> bool:
    """Return True when a sandboxed tool receipt records a passing test command."""
    return any(
        item.get("status") == "ok" and item.get("tests_passed") is True
        for item in _receipts(verification)
    )


def _markers(args: Mapping[str, Any]) -> tuple[str, str]:
    path = _norm(str(args.get("relative_path") or ""))
    query = str(args.get("query") or "")
    argv = args.get("argv")
    if not query and isinstance(argv, list):
        query = " ".join(str(part) for part in argv)
    return path, query


def _matches(tool_id: str, path: str, query: str, item: Mapping[str, Any]) -> bool:
    if str(item.get("tool_id") or "") != tool_id or item.get("status") != "ok":
        return False
    paths = {_norm(str(entry)) for entry in item.get("paths") or []}
    recorded_path = _norm(str(item.get("relative_path") or ""))
    if path and path not in paths and path != recorded_path:
        return False
    recorded = str(item.get("query") or "").casefold()
    return not query or recorded == query.casefold()


def _call_grounded(
    tool_id: str, args: Mapping[str, Any], receipts: Sequence[Mapping[str, Any]]
) -> bool:
    path, query = _markers(args)
    return any(_matches(tool_id, path, query, item) for item in receipts)


def _declared_findings(
    draft: Mapping[str, Any], receipts: Sequence[Mapping[str, Any]]
) -> list[dict[str, str]]:
    raw = draft.get("tool_calls")
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        return []
    findings: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        tool_id = str(item.get("tool_id") or "").strip()
        raw_args = item.get("arguments")
        args: Mapping[str, Any] = raw_args if isinstance(raw_args, Mapping) else {}
        if tool_id and not _call_grounded(tool_id, args, receipts):
            findings.append(
                _finding(tool_id, f"tool call {tool_id} is absent from execution receipts")
            )
    return findings


def _append_missing(
    findings: list[dict[str, str]], claim: str, detail: str, grounded: bool
) -> None:
    if not grounded:
        findings.append(_finding(claim, detail))


def _read_findings(corpus: str, receipts: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for match in _READ_RE.finditer(corpus):
        path = _norm(match.group(1))
        grounded = bool(path) and any(
            _matches("mcp-workspace-reader", path, "", item) for item in receipts
        )
        if path:
            _append_missing(
                findings, f"read {path}", f"file read {path} is absent from tool receipts", grounded
            )
    return findings


def _named_tool_findings(
    corpus: str, receipts: Sequence[Mapping[str, Any]]
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for match in _TOOL_RE.finditer(corpus):
        tool_id = match.group(1)
        grounded = any(
            str(item.get("tool_id")) == tool_id and item.get("status") == "ok" for item in receipts
        )
        _append_missing(
            findings, tool_id, f"tool call {tool_id} is absent from execution receipts", grounded
        )
    return findings


def _search_findings(corpus: str, receipts: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for match in _SEARCH_RE.finditer(corpus):
        query = match.group(1)
        grounded = any(_matches("workspace-text-search", "", query, item) for item in receipts)
        _append_missing(
            findings, query, f"search for {query} is absent from tool receipts", grounded
        )
    return findings


def _symbol_findings(corpus: str, receipts: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for match in _SYMBOL_RE.finditer(corpus):
        name = match.group(1)
        grounded = any(
            item.get("status") == "ok"
            and name in {str(symbol) for symbol in item.get("symbols") or []}
            for item in receipts
        )
        _append_missing(findings, name, f"symbol {name} is absent from tool receipts", grounded)
    return findings


def _text_findings(corpus: str, receipts: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    return (
        _read_findings(corpus, receipts)
        + _named_tool_findings(corpus, receipts)
        + _search_findings(corpus, receipts)
        + _symbol_findings(corpus, receipts)
    )


def collect_tool_findings(
    draft: Mapping[str, Any], corpus: str, verification: Mapping[str, Any]
) -> list[dict[str, str]]:
    """Return unverified tool, read, search, and symbol claims."""
    receipts = _receipts(verification)
    return _declared_findings(draft, receipts) + _text_findings(corpus, receipts)


__all__ = ["collect_tool_findings", "tool_tests_passed"]
