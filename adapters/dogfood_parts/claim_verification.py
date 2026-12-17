"""Zero-token claim-vs-execution verification for the dogfood builder loop."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.dogfood_parts.patcher import rollback_workspace_snapshot
from adapters.dogfood_parts.tool_grounding import collect_tool_findings, tool_tests_passed
from mprovenAI.harness.runtime_policy import redact_payload_values

_DELETE_VERBS = frozenset({"deleted", "delete", "deleting", "removed", "remove", "removing"})
_FILE_VERBS = (
    "created|create|creating|modified|modify|modifying|updated|update|updating|"
    "deleted|delete|deleting|removed|remove|removing|wrote|written|write|writing|"
    "added|add|adding|changed|change|changing"
)
_PATH = (
    r"[`'\"]?((?:[A-Za-z0-9_.@-]+[\\/])*[A-Za-z_][A-Za-z0-9_.@-]*\.[A-Za-z][A-Za-z0-9]{0,7})[`'\"]?"
)
_FILE_CLAIM_RE = re.compile(rf"(?i)\b({_FILE_VERBS})\s+(?:the\s+)?(?:file\s+|path\s+)?{_PATH}")
_SYMBOL_LEAD_RE = re.compile(
    rf"(?i)\b(?:added|add|adding|updated|update|updating|created|create|creating|introduced|defined)"
    rf"\s+(?:the\s+)?(?:async\s+)?(?:function|def|class|method|symbol)\s+"
    rf"[`'\"]?([A-Za-z_][A-Za-z0-9_]*)[`'\"]?(?:\s+(?:in|to|inside)\s+{_PATH})?"
)
_SYMBOL_TRAIL_RE = re.compile(
    rf"(?i)\b(?:function|class|method|symbol)\s+[`'\"]?([A-Za-z_][A-Za-z0-9_]*)[`'\"]?\s+"
    rf"(?:was\s+)?(?:added|updated|created|introduced|defined)(?:\s+(?:in|to|inside)\s+{_PATH})?"
)
_PASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("tests", re.compile(r"(?i)\b(?:unit\s+tests?|unittests?|tests?)\s+pass(?:ed|es)?\b")),
    ("tests", re.compile(r"(?i)\bpass(?:ed|es)?\s+(?:the\s+)?(?:unit\s+)?(?:tests?|unittests?)\b")),
    ("gates", re.compile(r"(?i)\b(?:deterministic\s+)?gates?\s+pass(?:ed|es)?\b")),
    ("gates", re.compile(r"(?i)\bpass(?:ed|es)?\s+(?:the\s+)?(?:deterministic\s+)?gates?\b")),
    ("verification", re.compile(r"(?i)\b(?:all\s+checks|verification)\s+pass(?:ed|es)?\b")),
    ("verification", re.compile(r"(?i)\bpass(?:ed|es)?\s+(?:the\s+)?verification\b")),
    ("verification", re.compile(r"(?i)\bverification checks pass(?:ed|es)?\b")),
)
_PASS_ALIASES = {
    alias: kind
    for kind, aliases in (
        ("tests", ("test", "tests", "unittest", "unit_tests")),
        ("gates", ("gate", "gates", "deterministic_gates")),
        ("verification", ("verification", "checks")),
    )
    for alias in aliases
}
FileClaim = tuple[str, str, bool]
SymbolClaim = tuple[str, str | None]


def _norm_rel(path: str) -> str | None:
    text = path.strip().strip("`'\"").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or ".." in text.split("/"):
        return None
    return text


def _file_action(verb: str) -> str:
    return "deleted" if verb.lower() in _DELETE_VERBS else "modified"


def _claim_corpus(draft: Mapping[str, Any]) -> str:
    parts = [
        str(draft[key]).strip()
        for key in ("plan", "summary")
        if isinstance(draft.get(key), str) and str(draft.get(key)).strip()
    ]
    return "\n".join(parts)


def _remember(seen: set[tuple[str, str]], key: tuple[str, str]) -> bool:
    if key in seen:
        return False
    seen.add(key)
    return True


def _structured_file_claims(
    draft: Mapping[str, Any], seen: set[tuple[str, str]]
) -> list[FileClaim]:
    raw = draft.get("claimed_files")
    claims: list[FileClaim] = []
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        return claims
    for item in raw:
        action, path = "modified", ""
        if isinstance(item, str):
            path = item.strip()
        elif isinstance(item, Mapping):
            path = str(item.get("path", "")).strip()
            action = _file_action(str(item.get("action", "modified")))
        rel = _norm_rel(path)
        key = (action, rel or path)
        if path and _remember(seen, key):
            claims.append((action, rel or path, rel is not None))
    return claims


def _text_file_claims(corpus: str, seen: set[tuple[str, str]]) -> list[FileClaim]:
    claims: list[FileClaim] = []
    for match in _FILE_CLAIM_RE.finditer(corpus):
        action = _file_action(match.group(1))
        rel = _norm_rel(match.group(2))
        key = (action, rel or match.group(2))
        if _remember(seen, key):
            claims.append((action, rel or match.group(2), rel is not None))
    return claims


def _symbol_from_item(item: Any) -> SymbolClaim | None:
    if isinstance(item, str) and item.strip():
        return item.strip(), None
    if isinstance(item, Mapping):
        name = str(item.get("name", "")).strip()
        raw_path = item.get("path")
        rel = _norm_rel(str(raw_path)) if isinstance(raw_path, str) and raw_path.strip() else None
        if name:
            return name, rel
    return None


def _collect_symbols(draft: Mapping[str, Any], corpus: str) -> list[SymbolClaim]:
    seen: set[tuple[str, str]] = set()
    claims: list[SymbolClaim] = []
    raw = draft.get("claimed_symbols")
    items = raw if isinstance(raw, Sequence) and not isinstance(raw, str) else ()
    for parsed in (_symbol_from_item(item) for item in items):
        if parsed and _remember(seen, (parsed[0], parsed[1] or "")):
            claims.append(parsed)
    for pattern in (_SYMBOL_LEAD_RE, _SYMBOL_TRAIL_RE):
        for match in pattern.finditer(corpus):
            rel = _norm_rel(match.group(2)) if match.group(2) else None
            key = (match.group(1), rel or "")
            if _remember(seen, key):
                claims.append((match.group(1), rel))
    return claims


def _collect_pass_kinds(draft: Mapping[str, Any], corpus: str) -> list[str]:
    seen: set[str] = set()
    kinds: list[str] = []
    raw = draft.get("claimed_checks")
    items = raw if isinstance(raw, Sequence) and not isinstance(raw, str) else ()
    for item in items:
        kind = _PASS_ALIASES.get(str(item).strip().lower())
        if kind and kind not in seen:
            seen.add(kind)
            kinds.append(kind)
    for kind, pattern in _PASS_PATTERNS:
        if kind not in seen and pattern.search(corpus):
            seen.add(kind)
            kinds.append(kind)
    return kinds


def _changed_set(changed_files: Sequence[str]) -> set[str]:
    return {rel for path in changed_files if (rel := _norm_rel(str(path)))}


def _file_finding(root: Path, claim: FileClaim, changed: set[str]) -> dict[str, str] | None:
    action, path, valid = claim
    label = f"{action} {path}"
    if not valid or path not in changed:
        return _finding("file", label, f"file claim {label} is outside the applied file set")
    exists = (root / path).is_file()
    if action == "deleted" and exists:
        return _finding("file", label, f"file claim deleted {path} remains on disk")
    if action != "deleted" and not exists:
        return _finding("file", label, f"file claim {action} {path} is absent from disk")
    return None


def _defined_symbols(path: Path) -> set[str] | None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeError):
        return None
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _py_paths(changed: set[str]) -> list[str]:
    return [path for path in sorted(changed) if path.endswith(".py")]


def _symbol_finding(root: Path, claim: SymbolClaim, changed: set[str]) -> dict[str, str] | None:
    name, rel = claim
    label = f"{name} in {rel}" if rel else name
    targets = [rel] if rel else _py_paths(changed)
    if rel and rel not in changed:
        return _finding(
            "symbol", label, f"symbol claim {name} names {rel} outside the applied file set"
        )
    if not targets:
        return _finding("symbol", label, f"symbol claim {name} has zero changed Python files")
    saw_parse_error = False
    for path in targets:
        defined = _defined_symbols(root / path)
        if defined is None:
            saw_parse_error = True
            continue
        if name in defined:
            return None
    if saw_parse_error:
        return _finding("symbol", label, f"symbol claim {name} awaits parseable Python content")
    return _finding("symbol", label, f"symbol claim {name} is absent from changed Python files")


def _outcome_ok(result: Mapping[str, Any]) -> bool:
    if result.get("passed") is True:
        return True
    status = str(result.get("status", "")).strip().lower()
    if status == "ok":
        return True
    code = result.get("returncode")
    return code == 0 and status not in {"blocked", "timeout", "failed", "error"}


def _checks_map(verification: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    raw = verification.get("checks")
    if not isinstance(raw, Mapping):
        return {}
    return {str(name): item for name, item in raw.items() if isinstance(item, Mapping)}


def _kind_grounded(kind: str, verification: Mapping[str, Any]) -> bool:
    if kind == "tests" and tool_tests_passed(verification):
        return True
    if verification.get("passed") is not True:
        return False
    checks = _checks_map(verification)
    if not checks or not all(_outcome_ok(item) for item in checks.values()):
        return False
    if kind == "verification":
        return True
    needle = "test" if kind == "tests" else "gate"
    return any(needle in name.lower() and _outcome_ok(item) for name, item in checks.items())


def _finding(kind: str, claim: str, detail: str) -> dict[str, str]:
    return {"kind": kind, "claim": claim[:180], "detail": detail[:240]}


def _summary(passed: bool, checked: int, unverified: int) -> str:
    if checked == 0:
        return "Claim verification found zero explicit file, symbol, or command claims."
    if passed:
        return f"Claim verification matched {checked} explicit claim(s) with execution receipts."
    return f"Claim verification recorded {unverified} unverified claim(s)."


def verify_execution_claims(
    workspace_root: Path | str,
    draft: Mapping[str, Any],
    changed_files: Sequence[str],
    verification: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Cross-check explicit drafter claims against files, AST symbols, and receipts."""
    root = Path(workspace_root)
    corpus = _claim_corpus(draft)
    seen: set[tuple[str, str]] = set()
    file_claims = _structured_file_claims(draft, seen) + _text_file_claims(corpus, seen)
    symbol_claims = _collect_symbols(draft, corpus)
    pass_kinds = _collect_pass_kinds(draft, corpus)
    changed = _changed_set(changed_files)
    receipt = verification if isinstance(verification, Mapping) else {}
    findings = [
        finding
        for claim in file_claims
        if (finding := _file_finding(root, claim, changed)) is not None
    ]
    findings.extend(
        finding
        for claim in symbol_claims
        if (finding := _symbol_finding(root, claim, changed)) is not None
    )
    findings.extend(
        _finding(
            "command", f"{kind} passed", f"command claim {kind} passed lacks a passing receipt"
        )
        for kind in pass_kinds
        if not _kind_grounded(kind, receipt)
    )
    findings.extend(collect_tool_findings(draft, corpus, receipt))
    checked = len(file_claims) + len(symbol_claims) + len(pass_kinds)
    passed = not findings
    report: dict[str, Any] = {
        "passed": passed,
        "status": "verified" if passed else "unverified",
        "summary": _summary(passed, checked, len(findings)),
        "unverified_claims": findings,
        "checked_claim_count": checked,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def settle_claim_gate(
    workspace_root: Path | str,
    draft: Mapping[str, Any],
    changed_files: Sequence[str],
    verification: Mapping[str, Any],
    snapshot: Any,
) -> dict[str, Any]:
    """Accept grounded claims, or roll back when a verified patch carries unverified claims."""
    report = verify_execution_claims(workspace_root, draft, changed_files, verification)
    if bool(verification.get("passed")) and bool(report.get("passed")):
        return {"action": "accept", "report": report, "failure": ""}
    if bool(verification.get("passed")):
        rollback_workspace_snapshot(snapshot)
        return {
            "action": "reject",
            "report": report,
            "failure": str(report.get("summary", "")).strip(),
        }
    base = str(verification.get("failure_summary", "")).strip()
    extra = "" if report.get("passed") else str(report.get("summary", "")).strip()
    return {"action": "defer", "report": report, "failure": f"{base} {extra}".strip()}


def attach_claim_verification(
    result: dict[str, Any], report: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Surface claim-verification status and redacted unverified claims on the result payload."""
    if isinstance(report, Mapping):
        payload = dict(report)
        raw = payload.get("unverified_claims")
        result["claim_verification"] = payload
        result["unverified_claims"] = list(raw) if isinstance(raw, list) else []
    else:
        result["claim_verification"] = None
        result["unverified_claims"] = []
    return result


__all__ = ["attach_claim_verification", "settle_claim_gate", "verify_execution_claims"]
