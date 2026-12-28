"""Declarative pattern tables for AST and regex anti-hardcoding checks."""

from __future__ import annotations

import re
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
ADAPTER_MODEL_BRAND_PATTERNS: tuple[str, ...] = (
    r"\bnano-banana[a-z0-9._:-]*\b",
    r"\borpheus[a-z0-9._:-]*\b",
    r"\briva-translate[a-z0-9._:-]*\b",
    r"\bstarcoder[a-z0-9._:-]*\b",
    r"\bgliner[a-z0-9._:-]*\b",
    r"\bwhisper[a-z0-9._:-]*\b",
    r"\bdevstral[a-z0-9._:-]*\b",
    r"\bdeepseek[a-z0-9._:-]*\b",
)
ADAPTER_MODEL_BRAND_RE = re.compile("|".join(ADAPTER_MODEL_BRAND_PATTERNS), re.IGNORECASE)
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
SELF_CHECK_SUFFIXES: tuple[str, ...] = (
    "code_check_rules/anti_hardcoding.py",
    "code_check_rules/anti_hardcoding_patterns.py",
)


def relative_posix(path: Path, base_dir: Path) -> str:
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def has_synthetic_prefix(name: str) -> bool:
    return name.startswith(SYNTHETIC_FIXTURE_PREFIXES)


def match_live_model_literal(text: str) -> str | None:
    cleaned = text.strip()
    if not cleaned or has_synthetic_prefix(cleaned):
        return None
    match = LIVE_MODEL_NAME_RE.search(cleaned)
    return match.group(0) if match is not None else None


def match_adapter_brand_literal(text: str) -> str | None:
    cleaned = text.strip()
    if not cleaned or has_synthetic_prefix(cleaned):
        return None
    match = ADAPTER_MODEL_BRAND_RE.search(cleaned)
    return match.group(0) if match is not None else None


__all__ = [
    "ADAPTER_MODEL_BRAND_PATTERNS",
    "ADAPTER_MODEL_BRAND_RE",
    "CATALOG_LOADER_NAMES",
    "LIVE_MODEL_NAME_PATTERNS",
    "LIVE_MODEL_NAME_RE",
    "SELF_CHECK_SUFFIXES",
    "SYNTHETIC_FIXTURE_PREFIXES",
    "has_synthetic_prefix",
    "match_adapter_brand_literal",
    "match_live_model_literal",
    "relative_posix",
]
