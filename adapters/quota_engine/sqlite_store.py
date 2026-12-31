"""Atomic SQLite runtime state store for quota windows, in-flight leases, and drain sessions."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.quota_engine.clock_resets import to_iso_utc, utc_now

DEFAULT_RUNTIME_STATE_DB_PATH = Path("ledger/runtime_state.sqlite")
RUNTIME_STATE_DB_ENV_VAR = "MPROVEN_RUNTIME_STATE_DB_PATH"
_SQLITE_BUSY_TIMEOUT_MS = 5000  # safety-invariant: bounded SQLite WAL lock wait

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS quota_windows_state (
    provider TEXT NOT NULL, scope_type TEXT NOT NULL, scope_key TEXT NOT NULL,
    window_name TEXT NOT NULL, metric TEXT NOT NULL, limit_value INTEGER,
    used_value INTEGER NOT NULL DEFAULT 0, reset_at_utc TEXT, blocked_until_utc TEXT,
    source TEXT NOT NULL DEFAULT 'catalog_seed', tier_unavailable INTEGER NOT NULL DEFAULT 0,
    last_429_reason TEXT, updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (provider, scope_type, scope_key, window_name)
);
CREATE TABLE IF NOT EXISTS in_flight_leases (
    lease_id TEXT PRIMARY KEY, provider TEXT NOT NULL, scope_type TEXT NOT NULL,
    scope_key TEXT NOT NULL, job_id TEXT NOT NULL,
    acquired_at_utc TEXT NOT NULL, expires_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS offline_drain_sessions (
    session_id TEXT PRIMARY KEY, mode TEXT NOT NULL, started_at_utc TEXT NOT NULL,
    ends_at_utc TEXT NOT NULL, wake_buffer_seconds INTEGER NOT NULL,
    use_post_reset_budget INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
    budget_plan_json TEXT NOT NULL, metrics_json TEXT NOT NULL, updated_at_utc TEXT NOT NULL
);
"""


def _guard_outside_catalogs(path: Path, *, catalogs_dir: Path | None = None) -> Path:
    resolved = path.resolve()
    protected = (catalogs_dir or Path("catalogs")).resolve()
    if resolved == protected or protected in resolved.parents:
        raise ValueError(
            f"runtime_state DB path {str(path)!r} resides inside protected catalogs/; "
            "persist runtime SQLite state strictly outside catalogs/."
        )
    return resolved


def resolve_runtime_state_db_path(
    explicit: Path | str | None = None, *, catalogs_dir: Path | None = None
) -> Path | str:
    """Resolve runtime SQLite path, isolating unittest runs to in-memory storage."""
    if explicit is not None:
        raw = str(explicit).strip()
        return (
            ":memory:"
            if raw == ":memory:"
            else _guard_outside_catalogs(Path(raw), catalogs_dir=catalogs_dir)
        )
    if env_val := os.environ.get(RUNTIME_STATE_DB_ENV_VAR, "").strip():
        return (
            ":memory:"
            if env_val == ":memory:"
            else _guard_outside_catalogs(Path(env_val), catalogs_dir=catalogs_dir)
        )
    if "unittest" in sys.modules:
        return ":memory:"
    return _guard_outside_catalogs(DEFAULT_RUNTIME_STATE_DB_PATH, catalogs_dir=catalogs_dir)


def _row_to_window_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "provider": str(row["provider"]),
        "scope_type": str(row["scope_type"]),
        "scope_key": str(row["scope_key"]),
        "window_name": str(row["window_name"]),
        "metric": str(row["metric"]),
        "limit_value": row["limit_value"],
        "used_value": int(row["used_value"] or 0),
        "reset_at_utc": row["reset_at_utc"],
        "blocked_until_utc": row["blocked_until_utc"],
        "source": str(row["source"]),
        "tier_unavailable": bool(row["tier_unavailable"]),
        "last_429_reason": row["last_429_reason"],
        "updated_at_utc": str(row["updated_at_utc"]),
    }


def _row_to_drain_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "session_id": str(row["session_id"]),
        "mode": str(row["mode"]),
        "started_at_utc": str(row["started_at_utc"]),
        "ends_at_utc": str(row["ends_at_utc"]),
        "wake_buffer_seconds": int(row["wake_buffer_seconds"]),
        "use_post_reset_budget": bool(row["use_post_reset_budget"]),
        "status": str(row["status"]),
        "budget_plan": json.loads(str(row["budget_plan_json"] or "{}")),
        "metrics": json.loads(str(row["metrics_json"] or "{}")),
        "updated_at_utc": str(row["updated_at_utc"]),
    }


class RuntimeStateStore:
    """Thread-safe WAL SQLite store backing ``UnifiedQuotaEngine`` and drain sessions."""

    def __init__(
        self, db_path: Path | str | None = None, *, catalogs_dir: Path | None = None
    ) -> None:
        resolved = resolve_runtime_state_db_path(db_path, catalogs_dir=catalogs_dir)
        self.db_path = resolved
        self._lock = threading.RLock()
        if isinstance(resolved, Path):
            resolved.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(resolved), timeout=5.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
            if isinstance(resolved, Path):
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        """Close the underlying SQLite connection cleanly."""
        with self._lock:
            self._conn.close()

    def get_window(
        self, provider: str, scope_type: str, scope_key: str, window_name: str
    ) -> dict[str, Any] | None:
        """Fetch one persisted quota window row, or None when absent."""
        sql = (
            "SELECT * FROM quota_windows_state "
            "WHERE provider=? AND scope_type=? AND scope_key=? AND window_name=?"
        )
        with self._lock:
            row = self._conn.execute(sql, (provider, scope_type, scope_key, window_name)).fetchone()
        return _row_to_window_dict(row) if row is not None else None

    def list_windows(
        self,
        *,
        provider: str | None = None,
        scope_type: str | None = None,
        scope_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """List persisted quota window rows with optional equality filters."""
        pairs = [
            (c, v)
            for c, v in (
                ("provider", provider),
                ("scope_type", scope_type),
                ("scope_key", scope_key),
            )
            if v is not None
        ]
        where = f"WHERE {' AND '.join(f'{c}=?' for c, _ in pairs)}" if pairs else ""
        sql = (
            f"SELECT * FROM quota_windows_state {where} "
            "ORDER BY provider, scope_type, scope_key, window_name"
        )
        with self._lock:
            rows = self._conn.execute(sql, [v for _, v in pairs]).fetchall()
        return [_row_to_window_dict(r) for r in rows]

    def clear_provider_tier_unavailable(self, provider: str) -> int:
        """Clear persisted ``tier_access`` and ``tier_unavailable`` flags for ``provider``."""
        clean = str(provider or "").strip().lower()
        if not clean:
            return 0
        now_iso = to_iso_utc(utc_now()) or ""
        with self._lock, self._conn:
            del_cur = self._conn.execute(
                "DELETE FROM quota_windows_state "
                "WHERE LOWER(provider)=? AND window_name='tier_access'",
                (clean,),
            )
            upd_cur = self._conn.execute(
                "UPDATE quota_windows_state SET tier_unavailable=0, blocked_until_utc=NULL, "
                "updated_at_utc=? WHERE LOWER(provider)=? AND tier_unavailable!=0",
                (now_iso, clean),
            )
        return int(del_cur.rowcount) + int(upd_cur.rowcount)

    def upsert_window(self, row: Mapping[str, Any]) -> None:
        """Atomically insert or update one ``quota_windows_state`` record."""
        updated = str(row.get("updated_at_utc") or to_iso_utc(utc_now()))
        sql = """
            INSERT INTO quota_windows_state (
                provider, scope_type, scope_key, window_name, metric, limit_value,
                used_value, reset_at_utc, blocked_until_utc, source,
                tier_unavailable, last_429_reason, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, scope_type, scope_key, window_name) DO UPDATE SET
                metric=excluded.metric, limit_value=excluded.limit_value,
                used_value=excluded.used_value, reset_at_utc=excluded.reset_at_utc,
                blocked_until_utc=excluded.blocked_until_utc, source=excluded.source,
                tier_unavailable=excluded.tier_unavailable,
                last_429_reason=excluded.last_429_reason,
                updated_at_utc=excluded.updated_at_utc
        """
        vals = (
            str(row["provider"]),
            str(row["scope_type"]),
            str(row["scope_key"]),
            str(row["window_name"]),
            str(row.get("metric") or "requests"),
            row.get("limit_value"),
            max(0, int(row.get("used_value") or 0)),
            row.get("reset_at_utc"),
            row.get("blocked_until_utc"),
            str(row.get("source") or "catalog_seed"),
            1 if row.get("tier_unavailable") else 0,
            row.get("last_429_reason"),
            updated,
        )
        with self._lock, self._conn:
            self._conn.execute(sql, vals)

    def acquire_lease(  # noqa: PLR0913
        self,
        *,
        lease_id: str,
        provider: str,
        scope_type: str,
        scope_key: str,
        job_id: str,
        acquired_at_utc: str,
        expires_at_utc: str,
    ) -> None:
        """Persist one active in-flight lease row."""
        sql = "INSERT OR REPLACE INTO in_flight_leases VALUES (?, ?, ?, ?, ?, ?, ?)"
        vals = (lease_id, provider, scope_type, scope_key, job_id, acquired_at_utc, expires_at_utc)
        with self._lock, self._conn:
            self._conn.execute(sql, vals)

    def release_lease(self, lease_id: str) -> bool:
        """Delete one in-flight lease row by primary key."""
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM in_flight_leases WHERE lease_id = ?", (lease_id,))
        return cur.rowcount > 0

    def purge_expired_leases(self, now_iso_utc: str) -> int:
        """Delete leases whose ``expires_at_utc <= now_iso_utc``."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM in_flight_leases WHERE expires_at_utc <= ?", (now_iso_utc,)
            )
        return int(cur.rowcount)

    def count_active_leases(
        self, *, provider: str, scope_type: str, scope_key: str, now_iso_utc: str
    ) -> int:
        """Return count of unexpired leases for the specified scope."""
        sql = (
            "SELECT COUNT(*) AS cnt FROM in_flight_leases "
            "WHERE provider=? AND scope_type=? AND scope_key=? AND expires_at_utc>?"
        )
        with self._lock:
            row = self._conn.execute(sql, (provider, scope_type, scope_key, now_iso_utc)).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def upsert_drain_session(self, session: Mapping[str, Any]) -> None:
        """Persist or update one ``offline_drain_sessions`` record."""
        updated = str(session.get("updated_at_utc") or to_iso_utc(utc_now()))
        sql = """
            INSERT INTO offline_drain_sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                mode=excluded.mode, started_at_utc=excluded.started_at_utc,
                ends_at_utc=excluded.ends_at_utc,
                wake_buffer_seconds=excluded.wake_buffer_seconds,
                use_post_reset_budget=excluded.use_post_reset_budget,
                status=excluded.status, budget_plan_json=excluded.budget_plan_json,
                metrics_json=excluded.metrics_json, updated_at_utc=excluded.updated_at_utc
        """
        vals = (
            str(session["session_id"]),
            str(session["mode"]),
            str(session["started_at_utc"]),
            str(session["ends_at_utc"]),
            max(0, int(session.get("wake_buffer_seconds") or 0)),
            1 if session.get("use_post_reset_budget") else 0,
            str(session.get("status") or "planned"),
            json.dumps(session.get("budget_plan") or {}, sort_keys=True),
            json.dumps(session.get("metrics") or {}, sort_keys=True),
            updated,
        )
        with self._lock, self._conn:
            self._conn.execute(sql, vals)

    def get_drain_session(self, session_id: str) -> dict[str, Any] | None:
        """Fetch one offline drain session by ``session_id``."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM offline_drain_sessions WHERE session_id=?", (session_id,)
            ).fetchone()
        return _row_to_drain_dict(row) if row is not None else None

    def get_active_drain_session(self) -> dict[str, Any] | None:
        """Return the most recently updated running drain session, if any."""
        sql = (
            "SELECT * FROM offline_drain_sessions "
            "WHERE status='running' ORDER BY updated_at_utc DESC LIMIT 1"
        )
        with self._lock:
            row = self._conn.execute(sql).fetchone()
        return _row_to_drain_dict(row) if row is not None else None


def blank_window_row(  # noqa: PLR0913
    provider: str,
    scope_type: str,
    scope_key: str,
    window_name: str,
    *,
    metric: str = "requests",
    limit: int | None = None,
    now_iso: str = "",
    source: str = "catalog_seed",
) -> dict[str, Any]:
    """Construct a default ``quota_windows_state`` record dict."""
    return {
        "provider": provider,
        "scope_type": scope_type,
        "scope_key": scope_key,
        "window_name": window_name,
        "metric": metric,
        "limit_value": limit,
        "used_value": 0,
        "reset_at_utc": None,
        "blocked_until_utc": None,
        "source": source,
        "tier_unavailable": False,
        "last_429_reason": None,
        "updated_at_utc": now_iso,
    }


__all__ = [
    "DEFAULT_RUNTIME_STATE_DB_PATH",
    "RUNTIME_STATE_DB_ENV_VAR",
    "RuntimeStateStore",
    "blank_window_row",
    "resolve_runtime_state_db_path",
]
