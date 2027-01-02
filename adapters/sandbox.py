"""Workspace-confined subprocess execution boundary under ``adapters/``.

Lives strictly outside ``src/mprovenAI/`` so core harness and pure projection modules
keep zero imports from external execution adapters. Enforces explicit ``shell=False``
argv execution, executable allowlisting, canonical workspace path and symlink
confinement, scrubbed minimal environment isolation, hard timeout termination,
bounded output truncation, and secret/PII redaction.

Focused helpers live under ``adapters/sandbox_parts`` and stay re-exported here.
"""

from adapters.sandbox_parts import (
    AST_REPO_MAP_SOURCE,
    DEFAULT_ALLOWED_ENV_KEYS,
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_TIMEOUT_SECONDS,
    DEFAULT_SANDBOX_TOOL_ID,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TOOLS_CATALOG_PATH,
    INVISIBLE_CONTROL_CHARS_RE,
    PROMPT_INJECTION_RULES,
    SHELL_METACHARACTERS,
    SYMBOL_READER_SOURCE,
    UNTRUSTED_DATA_BEGIN_PREFIX,
    UNTRUSTED_DATA_END_PREFIX,
    PromptInjectionRule,
    SandboxPolicy,
    SandboxProcessResult,
    SandboxProcessRunner,
    SandboxValidationResult,
    build_sandbox_policy_from_catalog,
    build_scrubbed_env,
    build_workspace_ast_repo_map,
    dispatch_catalog_tool,
    list_workspace_file_symbols,
    normalize_untrusted_text,
    read_workspace_symbol,
    resolve_confined_path,
    run_sandboxed_command,
    scan_untrusted_output,
    validate_sandbox_command,
    wrap_untrusted_output,
)

__all__ = [
    "AST_REPO_MAP_SOURCE",
    "DEFAULT_ALLOWED_ENV_KEYS",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_MAX_TIMEOUT_SECONDS",
    "DEFAULT_SANDBOX_TOOL_ID",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_TOOLS_CATALOG_PATH",
    "INVISIBLE_CONTROL_CHARS_RE",
    "PROMPT_INJECTION_RULES",
    "SHELL_METACHARACTERS",
    "SYMBOL_READER_SOURCE",
    "UNTRUSTED_DATA_BEGIN_PREFIX",
    "UNTRUSTED_DATA_END_PREFIX",
    "PromptInjectionRule",
    "SandboxPolicy",
    "SandboxProcessResult",
    "SandboxProcessRunner",
    "SandboxValidationResult",
    "build_sandbox_policy_from_catalog",
    "build_scrubbed_env",
    "build_workspace_ast_repo_map",
    "dispatch_catalog_tool",
    "list_workspace_file_symbols",
    "normalize_untrusted_text",
    "read_workspace_symbol",
    "resolve_confined_path",
    "run_sandboxed_command",
    "scan_untrusted_output",
    "validate_sandbox_command",
    "wrap_untrusted_output",
]
