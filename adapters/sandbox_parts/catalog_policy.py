"""Catalog-backed sandbox policy defaults and policy loader for ``adapters.sandbox``."""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_TOOLS_CATALOG_PATH = Path("catalogs/tools.json")
DEFAULT_SANDBOX_TOOL_ID = "sandboxed_command_runner"
DEFAULT_TIMEOUT_SECONDS = 30.0  # safety-invariant: fail-closed sandbox command timeout fallback
DEFAULT_MAX_TIMEOUT_SECONDS = 120.0  # safety-invariant: fail-closed sandbox max timeout bound
DEFAULT_MAX_OUTPUT_BYTES = 16384
DEFAULT_ALLOWED_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "PYTHONPATH",
    "PYTHONUTF8",
    "TEMP",
    "TMP",
    "HOME",
    "LANG",
    "LC_ALL",
)


@dataclass(frozen=True)
class SandboxPolicy:
    """Declarative execution boundary policy for workspace-confined subprocess runs."""

    workspace_root: Path
    allowed_executables: tuple[str, ...]
    allowed_env_keys: tuple[str, ...] = DEFAULT_ALLOWED_ENV_KEYS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_timeout_seconds: float = DEFAULT_MAX_TIMEOUT_SECONDS
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    tool_id: str = DEFAULT_SANDBOX_TOOL_ID


def _clean_str_tuple(items: Sequence[str]) -> tuple[str, ...]:
    """Normalize a string sequence into a tuple of non-blank stripped entries."""
    return tuple(text for item in items if (text := str(item).strip()))


def _load_tools_entry(
    tool_id: str,
    *,
    tools_catalog: Mapping[str, Any] | None = None,
    tools_catalog_path: Path = DEFAULT_TOOLS_CATALOG_PATH,
) -> Mapping[str, Any]:
    """Resolve one tool entry by ``tool_id`` from a mapping or sharded tools catalog."""
    payload: Mapping[str, Any] | None = tools_catalog
    if payload is None:
        loaded, err = load_catalog_payload(tools_catalog_path)
        if err is not None or loaded is None:
            raise ValueError(f"Unable to load tools catalog ({tools_catalog_path}): {err}")
        payload = loaded
    for entry in payload.get("tools", []):
        if isinstance(entry, Mapping) and str(entry.get("tool_id", "")).strip() == tool_id:
            return entry
    raise KeyError(f"Tool entry {tool_id!r} absent from tools catalog")


def _schema_default(entry: Mapping[str, Any], prop_name: str) -> Any:
    """Read ``input_schema.properties[prop_name].default`` from a catalog tool entry."""
    schema = entry.get("input_schema")
    props = schema.get("properties") if isinstance(schema, Mapping) else None
    prop = props.get(prop_name) if isinstance(props, Mapping) else None
    return prop.get("default") if isinstance(prop, Mapping) else None


def _resolve_catalog_bounds(
    entry: Mapping[str, Any],
    timeout_seconds: float | None,
    max_output_bytes: int | None,
) -> tuple[float, float, int]:
    """Compute effective timeout, max timeout, and output byte cap from a tool entry."""
    raw_ms = entry.get("timeout_ms")
    max_timeout = (
        max(0.1, float(raw_ms) / 1000.0)
        if isinstance(raw_ms, int | float) and raw_ms > 0
        else DEFAULT_MAX_TIMEOUT_SECONDS
    )
    raw_def = _schema_default(entry, "timeout_seconds")
    def_timeout = (
        min(float(raw_def), max_timeout)
        if isinstance(raw_def, int | float) and raw_def > 0
        else min(DEFAULT_TIMEOUT_SECONDS, max_timeout)
    )
    eff_timeout = min(float(timeout_seconds), max_timeout) if timeout_seconds else def_timeout
    raw_trunc = entry.get("return_truncation_limit")
    cat_bytes = (
        int(raw_trunc) if isinstance(raw_trunc, int) and raw_trunc > 0 else DEFAULT_MAX_OUTPUT_BYTES
    )
    eff_bytes = int(max_output_bytes) if max_output_bytes is not None else cat_bytes
    return eff_timeout, max_timeout, eff_bytes


def build_sandbox_policy_from_catalog(  # noqa: PLR0913
    workspace_root: Path | str,
    *,
    allowed_executables: Sequence[str] | None = None,
    tool_id: str = DEFAULT_SANDBOX_TOOL_ID,
    tools_catalog: Mapping[str, Any] | None = None,
    tools_catalog_path: Path = DEFAULT_TOOLS_CATALOG_PATH,
    timeout_seconds: float | None = None,
    max_output_bytes: int | None = None,
    allowed_env_keys: Sequence[str] | None = None,
) -> SandboxPolicy:
    """Construct a ``SandboxPolicy`` dynamically from ``catalogs/tools/`` metadata."""
    entry = _load_tools_entry(
        tool_id,
        tools_catalog=tools_catalog,
        tools_catalog_path=tools_catalog_path,
    )
    eff_timeout, max_timeout, eff_bytes = _resolve_catalog_bounds(
        entry,
        timeout_seconds,
        max_output_bytes,
    )
    executables = (
        _clean_str_tuple(allowed_executables)
        if allowed_executables is not None
        else (sys.executable,)
    )
    raw_env = _schema_default(entry, "allowed_env_keys")
    cat_env = (
        _clean_str_tuple(raw_env)
        if isinstance(raw_env, list) and raw_env
        else DEFAULT_ALLOWED_ENV_KEYS
    )
    env_keys = _clean_str_tuple(allowed_env_keys) if allowed_env_keys is not None else cat_env
    return SandboxPolicy(
        workspace_root=Path(workspace_root),
        allowed_executables=executables,
        allowed_env_keys=env_keys,
        timeout_seconds=eff_timeout,
        max_timeout_seconds=max_timeout,
        max_output_bytes=eff_bytes,
        tool_id=tool_id,
    )
