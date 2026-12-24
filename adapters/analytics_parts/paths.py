"""Path resolution and catalogs write-guard for the eval analytics warehouse."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Any

from adapters.model_check_parts.reports import _ensure_safe_output_path

ANALYTICS_DB_PATH_ENV = "MPROVEN_ANALYTICS_DB_PATH"
EVAL_TRACE_PATH_ENV = "MPROVEN_EVAL_TRACE_PATH"
REACH_OUTCOMES_PATH_ENV = "MPROVEN_REACH_OUTCOMES_PATH"
REWARD_CALIBRATION_PATH_ENV = "MPROVEN_REWARD_CALIBRATION_PATH"
DEFAULT_ANALYTICS_DIR = Path("ledger/analytics")
DEFAULT_EVAL_TRACE_PATH = Path("ledger/eval_traces.jsonl")
DEFAULT_REACH_OUTCOMES_PATH = DEFAULT_ANALYTICS_DIR / "reach_outcomes.jsonl"
DEFAULT_REWARD_CALIBRATION_PATH = DEFAULT_ANALYTICS_DIR / "reward_calibration.json"
SQLITE_FILENAME = "eval_warehouse.sqlite"
DUCKDB_FILENAME = "eval_warehouse.duckdb"


def catalogs_write_guard(path: Path | str, *, catalogs_dir: Path | None = None) -> Path:
    """Resolve ``path`` and reject writes that land inside ``catalogs/``."""
    return _ensure_safe_output_path(path, catalogs_dir=catalogs_dir)


def load_optional_module(module_name: str) -> Any:
    """Import an optional third-party module by name."""
    return importlib.import_module(module_name)


def duckdb_available() -> bool:
    """Return True when the optional DuckDB package imports cleanly."""
    try:
        load_optional_module("duckdb")
    except ModuleNotFoundError:
        return False
    return True


def default_db_filename(*, prefer_duckdb: bool | None = None) -> str:
    """Choose the default warehouse filename from backend availability."""
    use_duckdb = duckdb_available() if prefer_duckdb is None else prefer_duckdb
    return DUCKDB_FILENAME if use_duckdb else SQLITE_FILENAME


def resolve_analytics_db_path(
    explicit: Path | str | None = None,
    *,
    catalogs_dir: Path | None = None,
    prefer_duckdb: bool | None = None,
) -> Path:
    """Resolve the warehouse path from CLI, env override, or ``ledger/analytics/``."""
    if explicit:
        candidate = Path(explicit)
    elif override := os.environ.get(ANALYTICS_DB_PATH_ENV, "").strip():
        candidate = Path(override)
    else:
        candidate = DEFAULT_ANALYTICS_DIR / default_db_filename(prefer_duckdb=prefer_duckdb)
    return catalogs_write_guard(candidate, catalogs_dir=catalogs_dir)


def resolve_trajectory_input_path(explicit: Path | str | None = None) -> Path:
    """Resolve JSONL input from CLI, eval-trace env override, or the default ledger path."""
    if explicit:
        return Path(explicit)
    if override := os.environ.get(EVAL_TRACE_PATH_ENV, "").strip():
        return Path(override)
    return DEFAULT_EVAL_TRACE_PATH


def resolve_parquet_out_path(
    explicit: Path | str | None, *, catalogs_dir: Path | None = None
) -> Path | None:
    """Resolve an optional Parquet export directory outside ``catalogs/``."""
    if not explicit:
        return None
    return catalogs_write_guard(explicit, catalogs_dir=catalogs_dir)


def resolve_reach_outcomes_path(
    explicit: Path | str | None = None, *, catalogs_dir: Path | None = None
) -> Path:
    """Resolve delayed actual-outcome JSON/JSONL input strictly outside ``catalogs/``."""
    if explicit:
        candidate = Path(explicit)
    elif override := os.environ.get(REACH_OUTCOMES_PATH_ENV, "").strip():
        candidate = Path(override)
    else:
        candidate = DEFAULT_REACH_OUTCOMES_PATH
    return catalogs_write_guard(candidate, catalogs_dir=catalogs_dir)


def resolve_reward_calibration_path(
    explicit: Path | str | None = None, *, catalogs_dir: Path | None = None
) -> Path:
    """Resolve offline reward-calibration JSON output strictly outside ``catalogs/``."""
    if explicit:
        candidate = Path(explicit)
    elif override := os.environ.get(REWARD_CALIBRATION_PATH_ENV, "").strip():
        candidate = Path(override)
    else:
        candidate = DEFAULT_REWARD_CALIBRATION_PATH
    return catalogs_write_guard(candidate, catalogs_dir=catalogs_dir)
