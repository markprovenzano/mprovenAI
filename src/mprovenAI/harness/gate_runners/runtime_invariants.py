"""Isolated subprocess runner for ``adapter_runtime_invariants_gate``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SCRUB_ENV_KEYS: tuple[str, ...] = (
    "MPROVENAI_LOCAL_MODEL",
    "MPROVENAI_LOCAL_ENDPOINT",
    "BW_SESSION",
    "MPROVEN_QUOTA_STATE_PATH",
    "MPROVEN_MODEL_WATCHLIST_PATH",
)


def _build_isolated_env(base_dir: Path) -> dict[str, str]:
    """Construct a scrubbed subprocess environment keeping core and adapters cleanly isolated."""
    env = dict(os.environ)
    for key in _SCRUB_ENV_KEYS:
        env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    env["MPROVEN_RUNTIME_STATE_DB_PATH"] = ":memory:"
    root_str = str(base_dir.resolve())
    src_str = str((base_dir / "src").resolve())
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in (src_str, root_str, existing) if p]
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(parts))
    return env


def _format_invariant_failures(payload: Mapping[str, Any]) -> list[str]:
    invariants = payload.get("invariants")
    if not isinstance(invariants, list):
        return ["malformed invariant report payload"]
    failures: list[str] = []
    for item in invariants:
        if not isinstance(item, Mapping) or item.get("passed") is True:
            continue
        name = str(item.get("name") or "unknown_invariant")
        errs = item.get("errors")
        detail = "; ".join(str(e) for e in errs) if isinstance(errs, list) and errs else "failed"
        failures.append(f"{name}: {detail}")
    return failures or ["invariant suite returned passed=False with empty failure list"]


def _run_adapter_runtime_invariants_gate(
    _gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Execute ``python -m adapters.runtime_invariants`` in an isolated offline subprocess."""
    cmd = [sys.executable, "-m", "adapters.runtime_invariants"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(base_dir),
            env=_build_isolated_env(base_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"HIT adapter_runtime_invariants_gate: execution error ({exc})")
        return True

    raw_out = (proc.stdout or "").strip()
    payload: Mapping[str, Any] | None = None
    if raw_out:
        try:
            loaded = json.loads(raw_out.splitlines()[-1])
            if isinstance(loaded, Mapping):
                payload = loaded
        except json.JSONDecodeError:
            payload = None

    if proc.returncode != 0 or payload is None or not bool(payload.get("passed")):
        if payload is not None:
            failures = _format_invariant_failures(payload)
            print(f"HIT adapter_runtime_invariants_gate: {failures}")
        else:
            detail = (proc.stderr or raw_out or "no output").strip()[:400]
            print(f"HIT adapter_runtime_invariants_gate: exit={proc.returncode} {detail}")
        return True

    count = len(payload.get("invariants") or ())
    dur_ms = int(payload.get("total_duration_ms") or 0)
    print(f"PASS adapter_runtime_invariants_gate ({count} invariants, {dur_ms}ms)")
    return False


__all__ = ["_run_adapter_runtime_invariants_gate"]
