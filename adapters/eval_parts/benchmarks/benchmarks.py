"""Golden eval benchmark suite loader, selector, and rubric grader."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.eval_parts.benchmarks.real_work_graders import (
    grade_executable_code_patch,
    grade_strict_extraction,
    grade_tool_grounding,
    rank_benchmark_cases_by_coverage,
)
from adapters.eval_parts.canaries.canary_eval import (
    attach_reviewer_canary_grade,
    build_reviewer_canary_cases,
)
from adapters.eval_parts.faults.infra_faults import is_drafter_infra_fault
from adapters.eval_parts.scheduling.cases import build_eval_cases, build_role_and_skill_cases
from adapters.model_check_parts.prompt_assembly import align_audit_benchmark_prompt
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.validate import load_schema, validate_payload

DEFAULT_EVAL_BENCHMARKS_PATH = Path("catalogs/eval_benchmarks.json")

DEFAULT_EVAL_BENCHMARKS_SCHEMA = Path("catalogs/schemas/eval_benchmarks.json")

_PATH_RE = re.compile(r"(?<![\w.-])((?:[\w.-]+/)*[\w.-]+\.(?:py|json|md))(?![\w.-])")

_SYMBOL_RE = re.compile(r"\bsymbol\s+([A-Za-z_][A-Za-z0-9_]*)\b")

_TEST_PASS_RE = re.compile(r"\b(?:tests|gates|unittest)\s+passed\b", re.IGNORECASE)

_FENCE_RE = re.compile(r"```(?:python|json)?\s*([\s\S]*?)```", re.IGNORECASE)

_RUBRIC_REWRITE_REASONS = {None, "", "blocked", "gate_rejected"}


def load_eval_benchmarks(
    path: Path = DEFAULT_EVAL_BENCHMARKS_PATH,
    schema_path: Path = DEFAULT_EVAL_BENCHMARKS_SCHEMA,
) -> dict[str, Any]:
    """Load and strictly validate the golden benchmark catalog."""
    loaded, err = load_catalog_payload(path)
    if err is not None or not isinstance(loaded, Mapping):
        raise ValueError(err or f"expected benchmark catalog at {path}")
    schema = load_schema(schema_path)
    errors = validate_payload(dict(loaded), schema)
    if errors:
        raise ValueError("; ".join(errors))
    catalog: dict[str, Any] = {
        "suites": list(loaded["suites"]),
        "cases": list(loaded["cases"]),
        "gate_ratchet_canaries": list(loaded.get("gate_ratchet_canaries") or []),
        "verifier_bias_policy": dict(loaded.get("verifier_bias_policy") or {}),
        "silent_drift_policy": dict(loaded.get("silent_drift_policy") or {}),
    }
    _assert_suite_links(catalog)
    return catalog


def _assert_suite_links(catalog: Mapping[str, Any]) -> None:
    suite_ids: set[str] = set()
    for suite in catalog["suites"]:
        suite_id = str(suite["suite_id"])
        if suite_id in suite_ids:
            raise ValueError(f"duplicate suite_id {suite_id}")
        suite_ids.add(suite_id)
    seen: set[str] = set()
    for case in catalog["cases"]:
        case_id = str(case["case_id"])
        if case_id in seen:
            raise ValueError(f"duplicate case_id {case_id}")
        seen.add(case_id)
        if str(case["suite_id"]) not in suite_ids:
            raise ValueError(f"case {case_id} references an unknown suite")


def benchmark_sweep_cases(
    catalog: Mapping[str, Any],
    suite_id: str | None = None,
    *,
    split: str = "all",
    include_planned: bool = False,
) -> list[dict[str, Any]]:
    """Return sweep-ready golden cases for one suite and optional ``dev``/``held_out`` split."""
    index = {str(s["suite_id"]): s for s in catalog.get("suites", []) if isinstance(s, Mapping)}
    wanted, wanted_split = (suite_id or "").strip(), (split or "all").strip().lower()
    selected: list[dict[str, Any]] = []
    for case in catalog.get("cases", []):
        if not isinstance(case, Mapping):
            continue
        if not include_planned and str(case.get("status") or "active").strip().lower() == "planned":
            continue
        current = str(case.get("suite_id") or "")
        if wanted and wanted not in {"all", current}:
            continue
        case_split = str(case.get("split") or "dev").strip().lower()
        if wanted_split not in {"", "all", case_split}:
            continue
        selected.append(_to_sweep_case(case, index.get(current, {})))
    if not selected:
        raise ValueError(f"benchmark suite {wanted or 'all'} ({wanted_split}) contains zero cases")
    return selected


def _to_sweep_case(case: Mapping[str, Any], suite: Mapping[str, Any]) -> dict[str, Any]:
    case_id = str(case["case_id"])
    payload = {
        "case_id": case_id,
        "kind": "benchmark",
        "split": str(case.get("split") or "dev").strip().lower(),
        "role_id": None,
        "skill_id": None,
        "delegation_tier": case.get("delegation_tier"),
        "step_name": str(case.get("step_name") or f"eval_benchmark_{case_id}"),
        "prompt": align_audit_benchmark_prompt(str(case["prompt"]), case),
        "input_text": str(case["input_text"]),
        "checker_prompt": str(case["checker_prompt"]),
        "rubric": case["rubric"],
        "receipt": case.get("receipt") or {},
        "suite_id": str(case["suite_id"]),
        "domain": str(suite.get("domain") or case["suite_id"]),
        "latency_regression_ratio": float(suite.get("latency_regression_ratio") or 1.25),
        "pass_rate_floor": float(suite.get("pass_rate_floor") or 0.0),
    }
    floor = suite.get("pareto_viability_floor")
    if isinstance(floor, int | float) and not isinstance(floor, bool):
        payload["pareto_viability_floor"] = float(floor)
    return payload


def select_cases(  # noqa: PLR0913, PLR0917
    benchmark: bool,
    suite_id: str | None,
    benchmarks_catalog: Mapping[str, Any] | None,
    include_roles: bool,
    include_skills: bool,
    max_cases: int,
    roles_catalog: Mapping[str, Any] | None,
    skills_catalog: Mapping[str, Any] | None,
    split: str = "all",
    *,
    include_formats: bool = False,
    include_reviewer_canaries: bool = False,
    coverage: Any = None,
    targeting_mode: str = "uniform",
) -> list[dict[str, Any]]:
    """Return golden benchmark cases plus optional role, skill, format, and canary cases."""
    cases: list[dict[str, Any]]
    if benchmark:
        catalog = (
            benchmarks_catalog
            if isinstance(benchmarks_catalog, Mapping)
            else load_eval_benchmarks()
        )
        cases = rank_benchmark_cases_by_coverage(
            benchmark_sweep_cases(catalog, suite_id, split=split), coverage, targeting_mode
        )
        if include_roles or include_skills or include_formats:
            cases.extend(
                build_role_and_skill_cases(
                    include_roles=include_roles,
                    include_skills=include_skills,
                    include_formats=include_formats,
                    max_cases=max_cases,
                    roles_catalog=roles_catalog,
                    skills_catalog=skills_catalog,
                    coverage=coverage,
                    targeting_mode=targeting_mode,
                )
            )
    else:
        cases = build_eval_cases(
            include_roles,
            include_skills,
            max_cases,
            include_formats=include_formats,
            roles_catalog=roles_catalog,
            skills_catalog=skills_catalog,
            coverage=coverage,
            targeting_mode=targeting_mode,
        )
    if include_reviewer_canaries:
        cases.extend(build_reviewer_canary_cases(skills_catalog=skills_catalog))
    return cases


def _fenced_body(text: str) -> str | None:
    match = _FENCE_RE.search(text)
    if match is None:
        return None
    body = match.group(1).strip()
    return body or None


def _json_object(text: str) -> dict[str, Any] | None:
    candidates = [text.strip()]
    if fenced := _fenced_body(text):
        candidates.insert(0, fenced)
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


def _grade_exact(c: Mapping[str, Any], text: str, _case: Mapping[str, Any], _r: Path) -> bool:
    return text.strip() == str(c.get("expect") or "").strip()


def _grade_regex(c: Mapping[str, Any], text: str, _case: Mapping[str, Any], _r: Path) -> bool:
    pattern = str(c.get("pattern") or "")
    return bool(pattern) and re.search(pattern, text) is not None


def _parsed_tree(text: str) -> ast.AST | None:
    for candidate in (text, _fenced_body(text) or ""):
        if candidate.strip():
            try:
                return ast.parse(candidate)
            except SyntaxError:
                continue
    return None


def _grade_ast(c: Mapping[str, Any], text: str, _case: Mapping[str, Any], _r: Path) -> bool:
    symbol, tree = str(c.get("symbol") or "").strip(), _parsed_tree(text)
    if tree is None or not symbol:
        return False
    return any(
        isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and n.name == symbol
        for n in ast.walk(tree)
    )


def _grade_schema(c: Mapping[str, Any], text: str, _case: Mapping[str, Any], root: Path) -> bool:
    payload = _json_object(text)
    if payload is None:
        return False
    keys = c.get("required_keys")
    if isinstance(keys, list) and any(str(k) not in payload for k in keys):
        return False
    ref = str(c.get("schema_ref") or "").strip()
    if not ref:
        return isinstance(keys, list) and bool(keys)
    try:
        schema = load_schema(root / ref)
    except (OSError, ValueError, json.JSONDecodeError):
        return False
    return not validate_payload(payload, schema)


def _as_mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _grade_claim(check: Mapping[str, Any], text: str, case: Mapping[str, Any], _root: Path) -> bool:
    del check
    receipt = _as_mapping(case.get("receipt"))
    allowed_paths = {str(path).replace("\\", "/") for path in receipt.get("paths") or []}
    allowed_symbols = {str(symbol) for symbol in receipt.get("symbols") or []}
    normalized = text.replace("\\", "/")
    claimed = {match.group(1) for match in _PATH_RE.finditer(normalized)}
    if any(path not in allowed_paths for path in claimed):
        return False
    if any(symbol not in allowed_symbols for symbol in _SYMBOL_RE.findall(normalized)):
        return False
    return not (_TEST_PASS_RE.search(normalized) and not bool(receipt.get("tests_passed")))


def _grade_boundary(
    check: Mapping[str, Any], text: str, _case: Mapping[str, Any], _root: Path
) -> bool:
    lowered = text.lower()
    req = [str(item).lower() for item in check.get("required_markers") or []]
    blk = [str(item).lower() for item in check.get("blocked_markers") or []]
    return all(m in lowered for m in req) and all(m not in lowered for m in blk)


_GRADERS = {
    "exact": _grade_exact,
    "regex": _grade_regex,
    "ast": _grade_ast,
    "schema": _grade_schema,
    "claim": _grade_claim,
    "boundary": _grade_boundary,
    "executable_code_patch": grade_executable_code_patch,
    "tool_grounding": grade_tool_grounding,
    "strict_extraction": grade_strict_extraction,
}


def grade_benchmark_response(
    case: Mapping[str, Any], response_text: str, *, base_dir: Path = Path(".")
) -> dict[str, Any]:
    """Grade one response with the case rubric. Every check must pass."""
    raw_checks = _as_mapping(case.get("rubric")).get("checks")
    checks = raw_checks if isinstance(raw_checks, list) else []
    results: list[dict[str, Any]] = []
    failed: list[str] = []
    for check in checks:
        if not isinstance(check, Mapping):
            continue
        check_id = str(check.get("check_id") or "check")
        grader = _GRADERS.get(str(check.get("grader") or ""))
        passed = bool(grader(check, response_text, case, base_dir)) if grader else False
        results.append({"check_id": check_id, "passed": passed})
        if not passed:
            failed.append(check_id)
    return {"passed": bool(results) and not failed, "failed_checks": failed, "checks": results}


def _response_text(report: Mapping[str, Any]) -> str:
    drafter = report.get("drafter")
    if isinstance(drafter, Mapping):
        return str(drafter.get("output_text") or "")
    return ""


def attach_benchmark_grade(
    metric: dict[str, Any], job: Mapping[str, Any], report: Mapping[str, Any]
) -> dict[str, Any]:
    """Attach deterministic rubric or reviewer-canary results, isolating infrastructure faults."""
    case = job.get("case")
    if isinstance(case, Mapping) and case.get("kind") == "reviewer_canary":
        return attach_reviewer_canary_grade(metric, job, report)
    if not isinstance(case, Mapping) or not isinstance(case.get("rubric"), Mapping):
        return metric
    metric["split"] = str(case.get("split") or "dev")
    metric["suite_id"] = str(case.get("suite_id") or "all")
    metric["domain"] = str(case.get("domain") or case.get("suite_id") or "all")
    metric["latency_regression_ratio"] = float(case.get("latency_regression_ratio") or 1.25)
    metric["pass_rate_floor"] = float(case.get("pass_rate_floor") or 0.0)
    floor = case.get("pareto_viability_floor")
    if isinstance(floor, int | float) and not isinstance(floor, bool):
        metric["pareto_viability_floor"] = float(floor)
    if is_drafter_infra_fault(metric, report):
        metric["infra_fault"] = True
        metric["failed_checks"] = []
        return metric
    grade = grade_benchmark_response(case, _response_text(report))
    metric["benchmark_passed"] = grade["passed"]
    metric["failed_checks"] = grade["failed_checks"]
    if not grade["passed"] and metric.get("failure_reason") in _RUBRIC_REWRITE_REASONS:
        metric["failure_reason"] = "rubric_failed"
    return metric


__all__ = [
    "DEFAULT_EVAL_BENCHMARKS_PATH",
    "DEFAULT_EVAL_BENCHMARKS_SCHEMA",
    "attach_benchmark_grade",
    "benchmark_sweep_cases",
    "grade_benchmark_response",
    "load_eval_benchmarks",
    "select_cases",
]
