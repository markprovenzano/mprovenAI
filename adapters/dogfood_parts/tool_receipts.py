"""Execute drafter-declared workspace tool calls and capture structured receipts."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.sandbox_parts.dispatch import dispatch_catalog_tool

_MAX_CALLS = 8


def execute_declared_tools(
    workspace_root: Path | str,
    draft: Mapping[str, Any],
    *,
    tools_catalog: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Run up to eight declared tool calls and return their execution receipts."""
    raw = draft.get("tool_calls")
    if not isinstance(raw, list):
        return []
    receipts: list[dict[str, Any]] = []
    for item in raw[:_MAX_CALLS]:
        if not isinstance(item, Mapping):
            continue
        tool_id = str(item.get("tool_id") or "").strip()
        arguments = item.get("arguments") if isinstance(item.get("arguments"), Mapping) else {}
        if not tool_id:
            continue
        receipts.append(
            dispatch_catalog_tool(
                tool_id, arguments, workspace_root, tools_catalog=tools_catalog
            )
        )
    return receipts


__all__ = ["execute_declared_tools"]
