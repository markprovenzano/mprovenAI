"""Focused sandbox policy and subprocess runner helpers for ``adapters.sandbox``."""

from adapters.sandbox_parts.ast_tools import (
    AST_REPO_MAP_SOURCE,
    SYMBOL_READER_SOURCE,
    build_workspace_ast_repo_map,
    list_workspace_file_symbols,
    read_workspace_symbol,
)
from adapters.sandbox_parts.dispatch import dispatch_catalog_tool
from adapters.sandbox_parts.injection import (
    INVISIBLE_CONTROL_CHARS_RE,
    PROMPT_INJECTION_RULES,
    UNTRUSTED_DATA_BEGIN_PREFIX,
    UNTRUSTED_DATA_END_PREFIX,
    PromptInjectionRule,
    normalize_untrusted_text,
    scan_untrusted_output,
    wrap_untrusted_output,
)
from adapters.sandbox_parts.policy import (
    DEFAULT_ALLOWED_ENV_KEYS,
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_TIMEOUT_SECONDS,
    DEFAULT_SANDBOX_TOOL_ID,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TOOLS_CATALOG_PATH,
    SHELL_METACHARACTERS,
    SandboxPolicy,
    SandboxValidationResult,
    build_sandbox_policy_from_catalog,
    build_scrubbed_env,
    resolve_confined_path,
    validate_sandbox_command,
)
from adapters.sandbox_parts.runner import (
    SandboxProcessResult,
    SandboxProcessRunner,
    run_sandboxed_command,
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
