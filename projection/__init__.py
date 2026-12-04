"""Pure context projection package for minimal stateless agent prompts."""

from projection.project import (
    LEDGER_SLICE_FIELDS,
    project_context,
    project_ledger_slice,
    render_projected_prompt,
)

__all__ = [
    "LEDGER_SLICE_FIELDS",
    "project_context",
    "project_ledger_slice",
    "render_projected_prompt",
]
