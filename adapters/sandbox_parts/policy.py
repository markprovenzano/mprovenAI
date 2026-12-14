"""Workspace confinement, executable allowlisting, and scrubbed environment validation."""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from adapters.sandbox_parts.catalog_policy import (
    DEFAULT_ALLOWED_ENV_KEYS,
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_TIMEOUT_SECONDS,
    DEFAULT_SANDBOX_TOOL_ID,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_TOOLS_CATALOG_PATH,
    SandboxPolicy,
    build_sandbox_policy_from_catalog,
)

SHELL_METACHARACTERS: tuple[str, ...] = ("\x00", "\n", "\r", ";", "&&", "||", "|", "`", "$(")


@dataclass(frozen=True)
class SandboxValidationResult:
    """Deterministic pre-execution validation outcome for one sandbox command request."""

    allowed: bool
    resolved_cwd: Path | None
    resolved_argv: tuple[str, ...]
    effective_timeout_seconds: float
    violations: tuple[str, ...]


def _has_sep(value: str) -> bool:
    """Return True when ``value`` contains a POSIX or Windows path separator."""
    return "/" in value or "\\" in value


def _paths_equivalent(left: str, right: str) -> bool:
    """Compare two filesystem paths using both absolute and resolved canonical forms."""
    lp, rp = Path(left), Path(right)
    left_forms = {
        os.path.normcase(str(lp.absolute())),
        os.path.normcase(str(lp.resolve(strict=False))),
    }
    right_forms = {
        os.path.normcase(str(rp.absolute())),
        os.path.normcase(str(rp.resolve(strict=False))),
    }
    return bool(left_forms.intersection(right_forms))


def _executable_matches_entry(executable: str, allowed_entry: str) -> bool:
    """Return True when ``executable`` matches one allowlisted path or command name."""
    if not _has_sep(allowed_entry):
        if not _has_sep(executable) and os.path.normcase(executable) == os.path.normcase(
            allowed_entry
        ):
            return True
        located = shutil.which(allowed_entry)
        return located is not None and _paths_equivalent(executable, located)
    return _has_sep(executable) and _paths_equivalent(executable, allowed_entry)


def _contains_metacharacter(token: str) -> str | None:
    """Return the first disallowed shell metacharacter found in ``token``, or None."""
    for marker in SHELL_METACHARACTERS:
        if marker in token:
            return marker
    return None


def resolve_confined_path(
    workspace_root: Path,
    candidate: str | Path,
    *,
    label: str = "path",
) -> tuple[Path | None, str | None]:
    """Canonicalize ``candidate`` and confirm it remains strictly inside ``workspace_root``."""
    raw = str(candidate)
    if not raw.strip():
        return None, f"{label}: required non-empty workspace path"
    if "\x00" in raw:
        return None, f"{label}: null byte rejected"
    candidate_path = Path(raw)
    if ".." in candidate_path.parts:
        return None, f"{label}: parent traversal '..' blocked ({raw!r})"
    root = workspace_root.resolve()
    joined = candidate_path if candidate_path.is_absolute() else (root / candidate_path)
    try:
        resolved = joined.resolve(strict=False)
    except OSError as exc:
        return None, f"{label}: path resolution failed ({type(exc).__name__})"
    if not resolved.is_relative_to(root):
        return None, f"{label}: target escapes workspace root ({raw!r})"
    return resolved, None


def _norm_env_key(key: str, is_windows: bool) -> str:
    """Normalize an environment variable name for platform-appropriate lookup."""
    return key.upper() if is_windows else key


def _copy_allowed_env(
    source: Mapping[str, str], allowed_keys: tuple[str, ...], is_windows: bool
) -> dict[str, str]:
    """Copy only keys listed in ``allowed_keys`` from ``source``."""
    lookup = {_norm_env_key(k, is_windows): str(v) for k, v in source.items()}
    return {k: lookup[nk] for k in allowed_keys if (nk := _norm_env_key(k, is_windows)) in lookup}


def build_scrubbed_env(
    policy: SandboxPolicy,
    *,
    source_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct a minimal subprocess environment restricted strictly to ``allowed_env_keys``."""
    is_windows = os.name == "nt"
    scrubbed = _copy_allowed_env(
        os.environ if source_env is None else source_env, policy.allowed_env_keys, is_windows
    )
    allowed_set = {_norm_env_key(k, is_windows) for k in policy.allowed_env_keys}
    if extra_env:
        for key, value in extra_env.items():
            if _norm_env_key(key, is_windows) in allowed_set:
                scrubbed[key] = str(value)
    if _norm_env_key("PYTHONUTF8", is_windows) in allowed_set and not any(
        k.upper() == "PYTHONUTF8" for k in scrubbed
    ):
        scrubbed["PYTHONUTF8"] = "1"
    return scrubbed


def _validate_positional_arg_paths(args: Sequence[str], workspace_root: Path) -> list[str]:
    """Verify positional argv tokens stay free of traversal, root escapes, and escape symlinks."""
    violations: list[str] = []
    for index, arg in enumerate(args, start=1):
        if not arg or arg.startswith("-"):
            continue
        candidate = Path(arg)
        if ".." in candidate.parts or candidate.anchor:
            _, err = resolve_confined_path(workspace_root, arg, label=f"argv[{index}]")
            if err is not None:
                violations.append(err)
            continue
        try:
            if (workspace_root / candidate).is_symlink():
                _, err = resolve_confined_path(workspace_root, arg, label=f"argv[{index}]")
                if err is not None:
                    violations.append(err)
        except OSError:
            continue
    return violations


def _validate_argv_tokens(
    argv: Sequence[str], policy: SandboxPolicy, workspace_root: Path
) -> list[str]:
    """Validate argv shape, shell-injection markers, executable allowlist, and arg paths."""
    if isinstance(argv, str | bytes) or not argv:
        return ["argv: required non-empty sequence of string tokens"]
    violations: list[str] = []
    for index, token in enumerate(argv):
        if not isinstance(token, str):
            violations.append(f"argv[{index}]: expected string token")
            continue
        if (hit := _contains_metacharacter(token)) is not None:
            violations.append(f"argv[{index}]: shell metacharacter {hit!r} blocked")
    if violations:
        return violations
    executable = argv[0].strip()
    if not executable:
        return ["argv[0]: required non-blank executable"]
    if not policy.allowed_executables or not any(
        _executable_matches_entry(executable, entry) for entry in policy.allowed_executables
    ):
        violations.append(f"argv[0]: executable {executable!r} outside allowed_executables policy")
    violations.extend(_validate_positional_arg_paths(argv[1:], workspace_root))
    return violations


def _validate_cwd_and_paths(
    root: Path, cwd: str | Path | None, path_args: Sequence[str | Path]
) -> tuple[Path | None, list[str]]:
    """Verify requested working directory and declared path arguments stay inside ``root``."""
    violations: list[str] = []
    resolved_cwd: Path | None = root
    if cwd is not None:
        resolved_cwd, cwd_err = resolve_confined_path(root, cwd, label="cwd")
        if cwd_err is not None:
            violations.append(cwd_err)
        elif resolved_cwd is not None and not resolved_cwd.is_dir():
            violations.append(f"cwd: target directory unavailable ({cwd!r})")
    for index, target in enumerate(path_args):
        _, path_err = resolve_confined_path(root, target, label=f"path_args[{index}]")
        if path_err is not None:
            violations.append(path_err)
    return resolved_cwd, violations


def validate_sandbox_command(
    argv: Sequence[str],
    policy: SandboxPolicy,
    *,
    cwd: str | Path | None = None,
    path_args: Sequence[str | Path] = (),
    timeout_seconds: float | None = None,
) -> SandboxValidationResult:
    """Validate command argv, executable allowlist, workspace confinement, and bounds."""
    if not policy.workspace_root.exists() or not policy.workspace_root.is_dir():
        msg = f"workspace_root: directory unavailable ({policy.workspace_root})"
        return SandboxValidationResult(False, None, (), 0.0, (msg,))
    root = policy.workspace_root.resolve()
    violations: list[str] = []
    req_timeout = policy.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
    if req_timeout <= 0 or policy.max_timeout_seconds <= 0:
        violations.append("timeout_seconds: required positive timeout ceiling")
    if policy.max_output_bytes <= 0:
        violations.append("max_output_bytes: required positive output byte cap")
    eff_timeout = min(max(req_timeout, 0.0), max(policy.max_timeout_seconds, 0.0))
    violations.extend(_validate_argv_tokens(argv, policy, root))
    resolved_cwd, path_violations = _validate_cwd_and_paths(root, cwd, path_args)
    violations.extend(path_violations)
    return SandboxValidationResult(
        allowed=not violations,
        resolved_cwd=resolved_cwd if not violations else None,
        resolved_argv=tuple(argv) if not violations else (),
        effective_timeout_seconds=eff_timeout,
        violations=tuple(violations),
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
    "SandboxValidationResult",
    "build_sandbox_policy_from_catalog",
    "build_scrubbed_env",
    "resolve_confined_path",
    "validate_sandbox_command",
]
