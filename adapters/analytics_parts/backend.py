"""SQLite and optional DuckDB warehouse connections sharing one ANSI SQL surface."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .ddl import (
    ADDITIVE_DIM_MODEL_COLUMNS,
    ADDITIVE_FACT_TRIAL_COLUMNS,
    TABLE_DDL,
    VIEW_DDL,
    VIEW_NAMES,
)
from .paths import duckdb_available, load_optional_module


class WarehouseConnection:
    """Thin execute/fetch wrapper over SQLite or DuckDB connections."""

    def __init__(self, raw: Any, *, backend: str) -> None:
        self._raw = raw
        self.backend = backend

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        return self._raw.execute(sql, tuple(params))

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Any:
        cursor = self.execute(sql, params)
        return cursor.fetchone()

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[Any]:
        cursor = self.execute(sql, params)
        return list(cursor.fetchall())

    def commit(self) -> None:
        commit = getattr(self._raw, "commit", None)
        if callable(commit):
            commit()

    def close(self) -> None:
        self._raw.close()


def select_backend(db_path: Path) -> str:
    """Pick DuckDB when installed and the path is not an explicit SQLite file."""
    suffix = db_path.suffix.lower()
    if suffix in {".sqlite", ".sqlite3", ".db"}:
        return "sqlite"
    if suffix == ".duckdb":
        if not duckdb_available():
            raise RuntimeError("DuckDB warehouse path requested while duckdb is absent")
        return "duckdb"
    return "duckdb" if duckdb_available() else "sqlite"


def connect_warehouse(db_path: Path) -> WarehouseConnection:
    """Open a warehouse connection, creating parent directories as needed."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    backend = select_backend(db_path)
    if backend == "duckdb":
        duckdb = load_optional_module("duckdb")
        raw = duckdb.connect(str(db_path))
        return WarehouseConnection(raw, backend="duckdb")
    raw = sqlite3.connect(str(db_path))
    raw.execute("PRAGMA foreign_keys = ON")
    raw.isolation_level = None
    raw.execute("BEGIN")
    return WarehouseConnection(raw, backend="sqlite")


def _existing_table_columns(conn: WarehouseConnection, table_name: str) -> set[str]:
    """Return current column names for ``table_name`` across SQLite and DuckDB."""
    try:
        rows = conn.fetchall(f"PRAGMA table_info({table_name})")
        names = {str(row[1]) for row in rows if row and len(row) > 1}
        if names:
            return names
    except (sqlite3.Error, AttributeError, TypeError, ValueError, RuntimeError):
        names = set()
    try:
        rows = conn.fetchall(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?",
            (table_name,),
        )
        return {str(row[0]) for row in rows if row}
    except (sqlite3.Error, AttributeError, TypeError, ValueError, RuntimeError):
        return names


def _ensure_additive_columns(
    conn: WarehouseConnection, table_name: str, columns: Sequence[tuple[str, str]]
) -> None:
    """Add backwards-compatible columns on existing warehouses."""
    existing = _existing_table_columns(conn, table_name)
    for name, decl in columns:
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {name} {decl}")
        except (sqlite3.Error, AttributeError, TypeError, ValueError, RuntimeError):
            continue


def apply_schema(conn: WarehouseConnection) -> None:
    """Create tables and refresh versioned SQL views."""
    for statement in TABLE_DDL:
        conn.execute(statement)
    _ensure_additive_columns(conn, "dim_models", ADDITIVE_DIM_MODEL_COLUMNS)
    _ensure_additive_columns(conn, "fact_trials", ADDITIVE_FACT_TRIAL_COLUMNS)
    for name in VIEW_NAMES:
        conn.execute(f"DROP VIEW IF EXISTS {name}")
    for statement in VIEW_DDL:
        conn.execute(statement)
    conn.commit()


def export_partitioned_parquet(conn: WarehouseConnection, out_dir: Path) -> list[str]:
    """Export fact tables to partitioned Parquet when the DuckDB backend is active."""
    if conn.backend != "duckdb":
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    exported: list[str] = []
    for table in ("fact_trials", "fact_runs", "fact_reviews", "fact_tool_calls"):
        target = (out_dir / table).as_posix().replace("'", "''")
        conn.execute(f"COPY (SELECT * FROM {table}) TO '{target}.parquet' (FORMAT PARQUET)")
        exported.append(table)
    return exported
