"""Bitwarden CLI secret resolver and injectable command runner."""

from __future__ import annotations

import hashlib
import threading
import weakref
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.contracts import SecretValue

from .constants import (
    _CLI_NOT_FOUND_EXIT_CODE,
    _CLI_TIMEOUT_EXIT_CODE,
    DEFAULT_BITWARDEN_ITEM_PREFIX,
    DEFAULT_BITWARDEN_TIMEOUT_SECONDS,
)
from .namespace import live_secret


@dataclass(frozen=True)
class BitwardenCommandResult:
    """Normalized subprocess result returned by a Bitwarden CLI runner."""

    returncode: int
    stdout: str
    stderr: str


BitwardenCommandRunner = Callable[[Sequence[str]], BitwardenCommandResult]
_CacheKey = tuple[Any, ...]

_CACHE_LOCK = threading.Lock()
_BW_CLI_LOCK = threading.Lock()
_CACHE_EPOCH: list[int] = [0]
_RUNNER_CACHES: weakref.WeakKeyDictionary[Any, dict[_CacheKey, SecretValue]] = (
    weakref.WeakKeyDictionary()
)
_DEFAULT_CLI_CACHE: dict[_CacheKey, SecretValue] = {}


def session_fingerprint(session_token: str | None) -> str:
    """Return a non-secret SHA-256 digest of the Bitwarden session token."""
    raw = (session_token or "").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def clear_cache() -> None:
    """Drop every in-process cached ``SecretValue`` so later resolves spawn a fresh CLI call."""
    with _CACHE_LOCK:
        _CACHE_EPOCH[0] += 1
        _RUNNER_CACHES.clear()
        _DEFAULT_CLI_CACHE.clear()


def _cache_slot(
    runner: Any,
    fallback: dict[_CacheKey, SecretValue],
    shared_prefix: _CacheKey | None,
    item_name: str,
    fingerprint: str,
) -> tuple[dict[_CacheKey, SecretValue], _CacheKey]:
    """Return ``(bucket, key)``; default-CLI resolvers share one process-wide bucket."""
    key: _CacheKey = (item_name, fingerprint, _CACHE_EPOCH[0])
    if shared_prefix is not None:
        return _DEFAULT_CLI_CACHE, (*shared_prefix, *key)
    try:
        return _RUNNER_CACHES.setdefault(runner, {}), key
    except TypeError:
        return fallback, key


def _cached_secret(
    runner: Any,
    fallback: dict[_CacheKey, SecretValue],
    shared_prefix: _CacheKey | None,
    item_name: str,
    fingerprint: str,
) -> SecretValue | None:
    with _CACHE_LOCK:
        bucket, key = _cache_slot(runner, fallback, shared_prefix, item_name, fingerprint)
        return bucket.get(key)


def _store_cached_secret(  # noqa: PLR0913
    runner: Any,
    fallback: dict[_CacheKey, SecretValue],
    shared_prefix: _CacheKey | None,
    item_name: str,
    fingerprint: str,
    *,
    value: SecretValue,
) -> None:
    with _CACHE_LOCK:
        bucket, key = _cache_slot(runner, fallback, shared_prefix, item_name, fingerprint)
        bucket[key] = value


def _run_bitwarden_cli(
    args: Sequence[str],
    *,
    executable: str = "bw",
    timeout_seconds: int = DEFAULT_BITWARDEN_TIMEOUT_SECONDS,
) -> BitwardenCommandResult:
    """Execute the Bitwarden CLI safely with ``shell=False``, bounded timeout, and serialization.

    ``_BW_CLI_LOCK`` keeps concurrent worker threads from spawning overlapping ``bw``
    subprocesses that contend on the shared Bitwarden CLI state file.
    """
    shutil_mod = live_secret("shutil")
    subprocess_mod = live_secret("subprocess")
    resolved = shutil_mod.which(executable)
    if resolved is None:
        return BitwardenCommandResult(
            returncode=_CLI_NOT_FOUND_EXIT_CODE,
            stdout="",
            stderr=f"Bitwarden CLI executable {executable!r} not found on PATH",
        )
    cli_args = [resolved, *args]
    if "--nointeraction" not in cli_args:
        cli_args.append("--nointeraction")
    try:
        with _BW_CLI_LOCK:
            proc = subprocess_mod.run(
                cli_args,
                capture_output=True,
                text=True,
                check=False,
                shell=False,
                timeout=max(1, int(timeout_seconds)),
                stdin=subprocess_mod.DEVNULL,
            )
    except (OSError, subprocess_mod.TimeoutExpired) as exc:
        return BitwardenCommandResult(
            returncode=_CLI_TIMEOUT_EXIT_CODE,
            stdout="",
            stderr=f"Bitwarden CLI invocation failed ({type(exc).__name__})",
        )
    return BitwardenCommandResult(
        returncode=int(proc.returncode),
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
    )


def _extract_bitwarden_field_value(fields: Any, key_name: str) -> str | None:
    """Extract a matching non-empty custom field value from a Bitwarden item payload."""
    if not isinstance(fields, list):
        return None
    wanted = {key_name.strip().lower(), "api_key", "secret", "token"}
    for item in fields:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name", "")).strip().lower()
        value = item.get("value")
        if name in wanted and isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_bitwarden_secret(raw_stdout: str, key_name: str) -> str | None:
    """Extract a credential from a Bitwarden JSON item payload or plain-text output."""
    json_mod = live_secret("json")
    cleaned = raw_stdout.strip()
    if not cleaned:
        return None
    try:
        parsed = json_mod.loads(cleaned)
    except json_mod.JSONDecodeError:
        return cleaned
    if not isinstance(parsed, Mapping):
        return None
    login = parsed.get("login")
    password = login.get("password") if isinstance(login, Mapping) else None
    candidates = (
        password if isinstance(password, str) and password.strip() else None,
        _extract_bitwarden_field_value(parsed.get("fields"), key_name),
        parsed.get("notes")
        if isinstance(parsed.get("notes"), str) and str(parsed.get("notes")).strip()
        else None,
    )
    return next((str(val).strip() for val in candidates if val is not None), None)


def _parse_bitwarden_status(raw_stdout: str) -> str:
    """Parse ``bw status`` JSON output into a normalized vault status label."""
    json_mod = live_secret("json")
    try:
        parsed = json_mod.loads(raw_stdout)
    except json_mod.JSONDecodeError:
        return "unknown"
    if isinstance(parsed, Mapping):
        status = parsed.get("status")
        if isinstance(status, str) and status.strip():
            return status.strip().lower()
    return "unknown"


class BitwardenSecretResolver:
    """Edge-only ``SecretResolver`` backed by the Bitwarden CLI (``bw``).

    Resolves ``secret://bitwarden/<scope>/<key_name>`` to an item named
    ``<item_prefix>/<scope>/<key_name>`` (default ``mprovenAI/<scope>/<key_name>``)
    strictly behind a redacting ``SecretValue`` wrapper. Supports an injectable
    ``command_runner`` for deterministic testing without network or CLI calls.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        adapter_id: str = "bitwarden",
        item_prefix: str = DEFAULT_BITWARDEN_ITEM_PREFIX,
        allowed_environments: Collection[str] = ("local",),
        bw_executable: str = "bw",
        command_runner: BitwardenCommandRunner | None = None,
        session_getter: Callable[[str], str | None] | None = None,
        timeout_seconds: int = DEFAULT_BITWARDEN_TIMEOUT_SECONDS,
    ) -> None:
        cleaned = adapter_id.strip()
        if not cleaned:
            raise ValueError("adapter_id must be a non-blank string")
        self._adapter_id = cleaned
        self._item_prefix = item_prefix.strip().strip("/")
        self._allowed_environments = frozenset(
            str(item).strip() for item in allowed_environments if str(item).strip()
        )
        self._bw_executable = bw_executable.strip() or "bw"
        self._timeout_seconds = max(1, int(timeout_seconds))
        self._command_runner: BitwardenCommandRunner = (
            command_runner
            if command_runner is not None
            else lambda args: _run_bitwarden_cli(
                args,
                executable=self._bw_executable,
                timeout_seconds=self._timeout_seconds,
            )
        )
        os_mod = live_secret("os")
        self._session_getter: Callable[[str], str | None] = (
            os_mod.environ.get if session_getter is None else session_getter
        )
        self._local_cache: dict[_CacheKey, SecretValue] = {}
        self._shared_cache_prefix: _CacheKey | None = (
            (self._bw_executable, self._timeout_seconds) if command_runner is None else None
        )

    @property
    def adapter_id(self) -> str:
        """Cataloged secret adapter identifier (default ``bitwarden``)."""
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        """Return True when ``environment`` is authorized for Bitwarden resolution."""
        return environment.strip() in self._allowed_environments

    def expected_item_name(self, secret_ref: str) -> str:
        """Return the canonical Bitwarden vault item name for ``secret_ref``."""
        parsed = live_secret("parse_secret_ref")(secret_ref)
        if self._item_prefix:
            return f"{self._item_prefix}/{parsed.scope}/{parsed.key_name}"
        return f"{parsed.scope}/{parsed.key_name}"

    def _session_args(self) -> list[str]:
        """Return optional ``--session`` flags when ``BW_SESSION`` is set in the shell."""
        token = self._session_getter("BW_SESSION")
        if isinstance(token, str) and token.strip():
            return ["--session", token.strip()]
        return []

    def check_backend_readiness(self) -> dict[str, Any]:
        """Check Bitwarden CLI installation and vault unlock state without revealing secrets."""
        result = self._command_runner(["status", *self._session_args()])
        if result.returncode == _CLI_NOT_FOUND_EXIT_CODE:
            return {
                "adapter_id": self._adapter_id,
                "available": False,
                "unlocked": False,
                "vault_status": "cli_missing",
                "guidance": (
                    "Install the Bitwarden CLI (bw), sign in via 'bw login', and unlock via "
                    "'bw unlock' (exporting BW_SESSION), or choose os_keyring or local_env "
                    "for quick Point A to Point B testing."
                ),
            }
        vault_status = _parse_bitwarden_status(result.stdout)
        unlocked = result.returncode == 0 and vault_status == "unlocked"
        guidance = (
            "Bitwarden CLI is installed and unlocked for secret://bitwarden resolution."
            if unlocked
            else (
                f"Bitwarden vault status is '{vault_status}'. Run 'bw login' and 'bw unlock' "
                "to export BW_SESSION, or switch to os_keyring or local_env fast paths."
            )
        )
        return {
            "adapter_id": self._adapter_id,
            "available": True,
            "unlocked": unlocked,
            "vault_status": vault_status,
            "guidance": guidance,
        }

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        """Resolve ``secret://bitwarden/<scope>/<key_name>`` into a redacting ``SecretValue``."""
        parsed = live_secret("parse_secret_ref")(secret_ref)
        if parsed.adapter_id != self._adapter_id:
            raise PermissionError(
                f"secret_ref adapter {parsed.adapter_id!r} differs from resolver "
                f"{self._adapter_id!r}"
            )
        if not self.supports_environment(environment):
            raise PermissionError(
                f"secret resolver {self._adapter_id!r} excludes environment {environment!r}"
            )
        item_name = self.expected_item_name(parsed.raw_ref)
        session_token = self._session_getter("BW_SESSION")
        fingerprint = session_fingerprint(
            session_token.strip() if isinstance(session_token, str) else None
        )
        cache_args = (self._command_runner, self._local_cache, self._shared_cache_prefix, item_name)
        if cached := _cached_secret(*cache_args, fingerprint):
            return cached
        result = self._command_runner(["get", "item", item_name, *self._session_args()])
        if result.returncode == _CLI_NOT_FOUND_EXIT_CODE:
            raise OSError(f"Bitwarden CLI unavailable while resolving {parsed.raw_ref}")
        if result.returncode != 0:
            lower_err = result.stderr.lower()
            if "locked" in lower_err or "logged in" in lower_err or "unauthenticated" in lower_err:
                raise PermissionError(
                    f"Bitwarden vault is locked or unauthenticated for {parsed.raw_ref}; "
                    "run 'bw unlock' and export BW_SESSION"
                )
            raise KeyError(
                f"Bitwarden item {item_name!r} absent or unreadable for {parsed.raw_ref}"
            )
        raw_secret = _extract_bitwarden_secret(result.stdout, parsed.key_name)
        if not raw_secret:
            raise KeyError(
                f"Bitwarden item {item_name!r} contains no password, field, or note for "
                f"{parsed.raw_ref}"
            )
        wrapped = SecretValue(raw_secret, ref=parsed.raw_ref)
        _store_cached_secret(*cache_args, fingerprint, value=wrapped)
        return wrapped
