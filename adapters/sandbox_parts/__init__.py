"""Focused sandbox policy and subprocess runner helpers for ``adapters.sandbox``."""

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
    "DEFAULT_ALLOWED_ENV_KEYS",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_MAX_TIMEOUT_SECONDS",
    "DEFAULT_SANDBOX_TOOL_ID",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_TOOLS_CATALOG_PATH",
    "INVISIBLE_CONTROL_CHARS_RE",
    "PROMPT_INJECTION_RULES",
    "SHELL_METACHARACTERS",
    "UNTRUSTED_DATA_BEGIN_PREFIX",
    "UNTRUSTED_DATA_END_PREFIX",
    "PromptInjectionRule",
    "SandboxPolicy",
    "SandboxProcessResult",
    "SandboxProcessRunner",
    "SandboxValidationResult",
    "build_sandbox_policy_from_catalog",
    "build_scrubbed_env",
    "dispatch_catalog_tool",
    "normalize_untrusted_text",
    "resolve_confined_path",
    "run_sandboxed_command",
    "scan_untrusted_output",
    "validate_sandbox_command",
    "wrap_untrusted_output",
]
