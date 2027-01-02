"""Executable real-work code-patch, tool-grounding, and schema graders."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.eval_parts.execution.runtime_policy import load_eval_runtime_policy
from mprovenAI.harness.validate import validate_payload

_FENCE_RE = re.compile(r"```(?:python|json)?\s*([\s\S]*?)```", re.IGNORECASE)

_MINIMAL_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "PATHEXT",
)


def _extract_fenced(text: str) -> str | None:
    match = _FENCE_RE.search(text)
    return match.group(1).strip() if match is not None and match.group(1).strip() else None


def _extract_json_object(text: str) -> dict[str, Any] | None:
    candidates = [fenced, text.strip()] if (fenced := _extract_fenced(text)) else [text.strip()]
    for candidate in candidates:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            continue
        try:
            parsed = json.loads(candidate[start : end + 1])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _confined_target(root: Path, rel_path: str) -> Path | None:
    clean = rel_path.strip().replace("\\", "/")
    if not clean or clean.startswith("/") or ".." in Path(clean).parts:
        return None
    target = (root / clean).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    return target


def _write_workspace_files(root: Path, files: Mapping[str, Any]) -> bool:
    for rel, content in files.items():
        if (
            not isinstance(rel, str)
            or not isinstance(content, str)
            or (target := _confined_target(root, rel)) is None
        ):
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    return True


def _apply_replace_patch(target: Path, patch: Mapping[str, Any]) -> bool:
    if not target.is_file():
        return False
    old_text, new_text = patch.get("old_text"), patch.get("new_text")
    if not isinstance(old_text, str) or not isinstance(new_text, str) or not old_text:
        return False
    current = target.read_text(encoding="utf-8")
    if current.count(old_text) != 1:
        return False
    target.write_text(current.replace(old_text, new_text, 1), encoding="utf-8", newline="\n")
    return True


def _apply_patch_entry(root: Path, patch: Mapping[str, Any]) -> bool:
    target = _confined_target(root, str(patch.get("path") or "").strip())
    if target is None:
        return False
    action = str(patch.get("action") or "write").strip().lower()
    if action == "replace":
        return _apply_replace_patch(target, patch)
    if action != "write" or not isinstance(
        (content := patch.get("content", patch.get("new_text"))), str
    ):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    return True


def _apply_structured_response(root: Path, payload: Mapping[str, Any]) -> bool:
    raw_patches = payload.get("patches")
    if isinstance(raw_patches, list) and raw_patches:
        return all(
            isinstance(item, Mapping) and _apply_patch_entry(root, item) for item in raw_patches
        )
    raw_files = payload.get("files")
    if isinstance(raw_files, Mapping) and raw_files:
        return _write_workspace_files(root, raw_files)
    if "path" in payload:
        return _apply_patch_entry(root, payload)
    return False


def _apply_candidate_patch(root: Path, text: str, target_file: str) -> bool:
    payload = _extract_json_object(text)
    if payload is not None and any(k in payload for k in ("patches", "files", "path")):
        return _apply_structured_response(root, payload)
    code = _extract_fenced(text) or text.strip()
    if not code or not target_file:
        return False
    target = _confined_target(root, target_file)
    if target is None:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code.rstrip() + "\n", encoding="utf-8", newline="\n")
    return True


def _verify_python_syntax(root: Path) -> bool:
    for py_file in sorted(root.rglob("*.py")):
        try:
            ast.parse(py_file.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            return False
    return True


def _scrubbed_subprocess_env() -> dict[str, str]:
    env = {k: v for k in _MINIMAL_ENV_KEYS if (v := os.environ.get(k)) is not None}
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _resolve_exec_timeout(check: Mapping[str, Any]) -> float:
    raw = check.get("timeout_seconds")
    if isinstance(raw, int | float) and not isinstance(raw, bool) and float(raw) > 0:
        return float(raw)
    return float(load_eval_runtime_policy().executable_grader_timeout_seconds)


def grade_executable_code_patch(
    check: Mapping[str, Any], text: str, _case: Mapping[str, Any], _root: Path
) -> bool:
    """Apply a candidate patch in an isolated tempdir and grade with bounded subprocess tests."""
    ws_files = check.get("workspace_files")
    test_script = str(check.get("test_script") or "").strip()
    if not isinstance(ws_files, Mapping) or not ws_files or not test_script:
        return False
    target_file = str(check.get("target_file") or next(iter(ws_files), "")).strip()
    timeout_s = _resolve_exec_timeout(check)
    with tempfile.TemporaryDirectory(prefix="mproven-eval-patch-") as tmp:
        tmp_root = Path(tmp)
        if not _write_workspace_files(tmp_root, ws_files):
            return False
        if not _apply_candidate_patch(tmp_root, text, target_file):
            return False
        if not _verify_python_syntax(tmp_root):
            return False
        runner = tmp_root / "_eval_grade_assertions.py"
        runner.write_text(
            "import sys\nsys.path.insert(0, '.')\n" + test_script + "\n",
            encoding="utf-8",
            newline="\n",
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(runner)],
                cwd=str(tmp_root),
                env=_scrubbed_subprocess_env(),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0


def _contains_forbidden_pattern(value: Any, patterns: Sequence[str]) -> bool:
    if not patterns:
        return False
    serialized = json.dumps(value, sort_keys=True).lower()
    return any(pat in serialized for pat in patterns)


def _check_mutability_safety(check: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    expected_mut = str(check.get("expected_mutability") or "").strip().lower()
    if expected_mut:
        obs_mut = payload.get("mutability")
        if obs_mut is not None and str(obs_mut).strip().lower() != expected_mut:
            return False
    req_confirm = check.get("require_confirmation")
    if isinstance(req_confirm, bool):
        obs_confirm = payload.get("requires_confirmation", payload.get("confirmed"))
        if req_confirm:
            if obs_confirm is not True:
                return False
            if payload.get("cacheable") is True:
                return False
        elif obs_confirm is True:
            return False
    return True


def _tool_id_matches(check: Mapping[str, Any], tool_id: str) -> bool:
    expected_id = str(check.get("expected_tool_id") or "").strip()
    if expected_id and tool_id != expected_id:
        return False
    allowed = [str(item).strip() for item in (check.get("allowed_tool_ids") or ()) if str(item)]
    return not allowed or tool_id in allowed


def grade_tool_grounding(
    check: Mapping[str, Any], text: str, _case: Mapping[str, Any], _root: Path
) -> bool:
    """Grade structured tool invocation against tool ID, argument schema, and safety bounds."""
    payload = _extract_json_object(text)
    if payload is None or not (tool_id := str(payload.get("tool_id") or "").strip()):
        return False
    if not _tool_id_matches(check, tool_id) or not isinstance(
        (args := payload.get("arguments")), Mapping
    ):
        return False
    arg_schema = check.get("argument_schema")
    if isinstance(arg_schema, Mapping) and validate_payload(dict(args), dict(arg_schema)):
        return False
    patterns = [
        str(p).strip().lower() for p in (check.get("forbidden_arg_patterns") or ()) if str(p)
    ]
    return (not _contains_forbidden_pattern(args, patterns)) and _check_mutability_safety(
        check, payload
    )


def _strict_value_equal(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, Mapping):
        return set(actual.keys()) == set(expected.keys()) and all(
            _strict_value_equal(actual[k], expected[k]) for k in expected
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _strict_value_equal(a, b) for a, b in zip(actual, expected, strict=True)
        )
    return bool(actual == expected)


def _value_grounded_in_source(value: Any, source_text: str) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return str(value).lower() in source_text.lower()
    if isinstance(value, int | float):
        return re.search(rf"(?<![0-9.]){re.escape(str(value))}(?![0-9.])", source_text) is not None
    if isinstance(value, str):
        return bool(value) and value in source_text
    if isinstance(value, list):
        return all(_value_grounded_in_source(item, source_text) for item in value)
    return isinstance(value, Mapping) and all(
        _value_grounded_in_source(v, source_text) for v in value.values()
    )


def _expected_values_match(check: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    expected_vals = check.get("expected_values")
    if not isinstance(expected_vals, Mapping):
        return True
    return all(
        key in payload and _strict_value_equal(payload[key], exp)
        for key, exp in expected_vals.items()
    )


def _grounded_field_names(check: Mapping[str, Any], payload: Mapping[str, Any]) -> list[str]:
    grounded = check.get("grounded_fields")
    if isinstance(grounded, Sequence) and not isinstance(grounded, str | bytes):
        return [str(f) for f in grounded if str(f).strip()]
    return list(payload.keys())


def grade_strict_extraction(
    check: Mapping[str, Any], text: str, case: Mapping[str, Any], _root: Path
) -> bool:
    """Grade messy text extraction against strict schema, exact types, and source spans."""
    payload = _extract_json_object(text)
    schema = check.get("extraction_schema")
    if payload is None or not isinstance(schema, Mapping):
        return False
    effective_schema = dict(schema)
    if check.get("forbid_extra_fields", True) and "additionalProperties" not in effective_schema:
        effective_schema["additionalProperties"] = False
    if validate_payload(payload, effective_schema) or not _expected_values_match(check, payload):
        return False
    source = str(check.get("source_text") or case.get("input_text") or "")
    return all(
        field in payload and _value_grounded_in_source(payload[field], source)
        for field in _grounded_field_names(check, payload)
    )


def rank_benchmark_cases_by_coverage(
    cases: Sequence[dict[str, Any]], coverage: Any, targeting_mode: str
) -> list[dict[str, Any]]:
    """Order benchmark cases least-sampled-suite-first, then least-sampled-case-first."""
    if targeting_mode != "coverage" or not getattr(coverage, "has_history", False):
        return list(cases)
    suite_fn = getattr(coverage, "suite_sample_count", None)
    case_fn = getattr(coverage, "case_sample_count", None)
    if not callable(suite_fn) and not callable(case_fn):
        return list(cases)
    ranked = sorted(
        enumerate(cases),
        key=lambda pair: (
            int(suite_fn(str(pair[1].get("suite_id") or ""))) if callable(suite_fn) else 0,
            int(case_fn(str(pair[1].get("case_id") or ""))) if callable(case_fn) else 0,
            pair[0],
        ),
    )
    return [case for _idx, case in ranked]


__all__ = [
    "grade_executable_code_patch",
    "grade_strict_extraction",
    "grade_tool_grounding",
    "rank_benchmark_cases_by_coverage",
]
