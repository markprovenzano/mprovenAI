"""Workspace-confined subprocess execution boundary under ``adapters/``.

Lives strictly outside ``src/mprovenAI/`` so core harness and pure projection modules
keep zero imports from external execution adapters. Enforces explicit ``shell=False``
argv execution, executable allowlisting, canonical workspace path and symlink
confinement, scrubbed minimal environment isolation, hard timeout termination,
bounded output truncation, and secret/PII redaction.

Focused helpers live under ``adapters/sandbox_parts`` and stay re-exported here.
"""

from adapters.sandbox_parts import (
    DEFAULT_ALLOWED_ENV_KEYS,
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_TIMEOUT_SECONDS,
    DEFAULT_SANDBOX_TOOL_ID,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TOOLS_CATALOG_PATH,
    SHELL_METACHARACTERS,
    SandboxPolicy,
    SandboxProcessResult,
    SandboxProcessRunner,
    SandboxValidationResult,
    build_sandbox_policy_from_catalog,
    build_scrubbed_env,
    resolve_confined_path,
    run_sandboxed_command,
    validate_sandbox_command,
)

__all__ = [
    "DEFAULT_ALLOWED_ENV_KEYS",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_MAX_TIMEOUT_SECONDS",
    "DEFAULT_SANDBOX_TOOL_ID",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_TOOLS_CATALOG_PATH",
    "SHELL_METACHARACTERS",
    "SandboxPolicy",
    "SandboxProcessResult",
    "SandboxProcessRunner",
    "SandboxValidationResult",
    "build_sandbox_policy_from_catalog",
    "build_scrubbed_env",
    "resolve_confined_path",
    "run_sandboxed_command",
    "validate_sandbox_command",
]
