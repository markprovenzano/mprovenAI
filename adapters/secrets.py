"""Isolated multi-backend secret-store resolvers outside ``src/mprovenAI/``.

Provides concrete stdlib-only ``SecretResolver`` implementations for:
- ``BitwardenSecretResolver`` (preferred user-owned vault via ``bw`` CLI),
- ``OsKeyringSecretResolver`` (fast-path desktop keychain via optional ``keyring``),
- ``build_default_secret_resolver_registry`` (combining Bitwarden, OS keyring, and
  ``EnvSecretResolver`` governed declaratively by ``catalogs/secrets.json``), and
- ``list_secret_backend_options`` (sorting selectable backends purely from catalog metadata).

Raw credential values stay strictly wrapped inside ``SecretValue`` and remain absent
from exceptions, diagnostics, logs, Git, and core modules.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.contracts import (
    EnvSecretResolver,
    SecretResolver,
    SecretResolverRegistry,
    SecretValue,
    parse_secret_ref,
)

DEFAULT_BITWARDEN_ITEM_PREFIX = "mprovenAI"
DEFAULT_KEYRING_SERVICE_PREFIX = "mprovenAI"
DEFAULT_BITWARDEN_TIMEOUT_SECONDS = 15
_MAX_PREFERENCE_RANK = 999
_CLI_NOT_FOUND_EXIT_CODE = 127
_CLI_TIMEOUT_EXIT_CODE = 124


@dataclass(frozen=True)
class BitwardenCommandResult:
    """Normalized subprocess result returned by a Bitwarden CLI runner."""

    returncode: int
    stdout: str
    stderr: str


BitwardenCommandRunner = Callable[[Sequence[str]], BitwardenCommandResult]
KeyringGetter = Callable[[str, str], str | None]


def _run_bitwarden_cli(
    args: Sequence[str],
    *,
    executable: str = "bw",
    timeout_seconds: int = DEFAULT_BITWARDEN_TIMEOUT_SECONDS,
) -> BitwardenCommandResult:
    """Execute the Bitwarden CLI safely with ``shell=False`` and bounded timeout."""
    resolved = shutil.which(executable)
    if resolved is None:
        return BitwardenCommandResult(
            returncode=_CLI_NOT_FOUND_EXIT_CODE,
            stdout="",
            stderr=f"Bitwarden CLI executable {executable!r} not found on PATH",
        )
    try:
        proc = subprocess.run(
            [resolved, *args],
            capture_output=True,
            text=True,
            check=False,
            shell=False,
            timeout=max(1, int(timeout_seconds)),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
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
    cleaned = raw_stdout.strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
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
    try:
        parsed = json.loads(raw_stdout)
    except json.JSONDecodeError:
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
        self._session_getter: Callable[[str], str | None] = (
            os.environ.get if session_getter is None else session_getter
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
        parsed = parse_secret_ref(secret_ref)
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
        parsed = parse_secret_ref(secret_ref)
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
        return SecretValue(raw_secret, ref=parsed.raw_ref)


class OsKeyringSecretResolver:
    """Fast-path local ``SecretResolver`` backed by the OS keychain via optional ``keyring``.

    Maps ``secret://os_keyring/<scope>/<key_name>`` deterministically to
    ``service="<service_prefix>:<scope>"`` and ``account="<key_name>"``. Imports
    ``keyring`` lazily so core dependencies remain stdlib-only, and accepts an
    injectable ``keyring_getter`` for deterministic testing.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        adapter_id: str = "os_keyring",
        service_prefix: str = DEFAULT_KEYRING_SERVICE_PREFIX,
        allowed_environments: Collection[str] = ("local",),
        keyring_getter: KeyringGetter | None = None,
        module_loader: Callable[[str], Any] | None = None,
    ) -> None:
        cleaned = adapter_id.strip()
        if not cleaned:
            raise ValueError("adapter_id must be a non-blank string")
        self._adapter_id = cleaned
        self._service_prefix = service_prefix.strip() or DEFAULT_KEYRING_SERVICE_PREFIX
        self._allowed_environments = frozenset(
            str(item).strip() for item in allowed_environments if str(item).strip()
        )
        self._keyring_getter = keyring_getter
        self._module_loader: Callable[[str], Any] = (
            (lambda name: importlib.import_module(name))
            if module_loader is None
            else module_loader
        )

    @property
    def adapter_id(self) -> str:
        """Cataloged secret adapter identifier (default ``os_keyring``)."""
        return self._adapter_id

    def supports_environment(self, environment: str) -> bool:
        """Return True when ``environment`` is authorized for OS keyring resolution."""
        return environment.strip() in self._allowed_environments

    def expected_service_and_account(self, secret_ref: str) -> tuple[str, str]:
        """Return ``(service_name, account_name)`` for ``secret_ref``."""
        parsed = parse_secret_ref(secret_ref)
        return f"{self._service_prefix}:{parsed.scope}", parsed.key_name

    def _load_keyring_module(self) -> Any:
        """Lazily load the optional ``keyring`` package or raise ``OSError``."""
        try:
            return self._module_loader("keyring")
        except ModuleNotFoundError as exc:
            raise OSError(
                "Python 'keyring' package is absent; install via 'pip install keyring' or "
                "use bitwarden or local_env from catalogs/secrets.json"
            ) from exc

    def check_backend_readiness(self) -> dict[str, Any]:
        """Check whether OS keyring support is available without reading raw credentials."""
        if self._keyring_getter is not None:
            return {
                "adapter_id": self._adapter_id,
                "available": True,
                "backend": "injected_keyring_getter",
                "guidance": "OS keyring resolver is configured and ready for secret://os_keyring.",
            }
        try:
            mod = self._load_keyring_module()
            get_kr = getattr(mod, "get_keyring", None)
            backend_name = type(get_kr()).__name__ if callable(get_kr) else "keyring"
        except (OSError, RuntimeError) as exc:
            return {
                "adapter_id": self._adapter_id,
                "available": False,
                "backend": None,
                "guidance": str(exc),
            }
        return {
            "adapter_id": self._adapter_id,
            "available": True,
            "backend": backend_name,
            "guidance": (
                f"OS keyring backend ({backend_name}) is ready. Save entries outside Git via "
                "'python -m keyring set mprovenAI:<scope> <key_name>'."
            ),
        }

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        """Resolve ``secret://os_keyring/<scope>/<key_name>`` into a redacting ``SecretValue``."""
        parsed = parse_secret_ref(secret_ref)
        if parsed.adapter_id != self._adapter_id:
            raise PermissionError(
                f"secret_ref adapter {parsed.adapter_id!r} differs from resolver "
                f"{self._adapter_id!r}"
            )
        if not self.supports_environment(environment):
            raise PermissionError(
                f"secret resolver {self._adapter_id!r} excludes environment {environment!r}"
            )
        service, account = self.expected_service_and_account(parsed.raw_ref)
        if self._keyring_getter is not None:
            raw_val = self._keyring_getter(service, account)
        else:
            mod = self._load_keyring_module()
            get_pw = getattr(mod, "get_password", None)
            if not callable(get_pw):
                raise OSError("keyring module missing get_password callable")
            raw_val = get_pw(service, account)
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise KeyError(
                f"OS keyring entry ({service!r}, {account!r}) is unset for {parsed.raw_ref}"
            )
        return SecretValue(raw_val.strip(), ref=parsed.raw_ref)


def _catalog_preference_rank(entry: Mapping[str, Any]) -> int:
    """Return catalog-declared ``preference_rank`` or a fallback rank."""
    raw = entry.get("preference_rank")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    return _MAX_PREFERENCE_RANK


def _registered_ids_from_resolver(secret_resolver: SecretResolver | None) -> set[str]:
    """Return adapter IDs currently registered on ``secret_resolver``."""
    if secret_resolver is None:
        return set()
    reg_ids = getattr(secret_resolver, "registered_adapter_ids", None)
    if isinstance(reg_ids, Sequence) and not isinstance(reg_ids, str | bytes):
        return {str(item).strip() for item in reg_ids if str(item).strip()}
    return {secret_resolver.adapter_id}


def list_secret_backend_options(
    secrets_catalog: Mapping[str, Any] | None,
    *,
    environment: str = "local",
    secret_resolver: SecretResolver | None = None,
) -> list[dict[str, Any]]:
    """Return catalog-ordered secret backend options purely from ``catalogs/secrets.json``."""
    if not isinstance(secrets_catalog, Mapping):
        return []
    raw_adapters = secrets_catalog.get("adapters", [])
    if not isinstance(raw_adapters, list):
        return []

    registered = _registered_ids_from_resolver(secret_resolver)
    entries = [item for item in raw_adapters if isinstance(item, Mapping) and item.get("id")]
    ordered = sorted(entries, key=lambda item: (_catalog_preference_rank(item), str(item["id"])))

    options: list[dict[str, Any]] = []
    for entry in ordered:
        adapter_id = str(entry["id"]).strip()
        guidance = entry.get("onboarding_guidance", {})
        allowed_envs = entry.get("allowed_environments", [])
        env_ok = (
            not isinstance(allowed_envs, list) or not allowed_envs or environment in allowed_envs
        )
        options.append(
            {
                "adapter_id": adapter_id,
                "status": str(entry.get("status", "planned")),
                "preference_rank": _catalog_preference_rank(entry),
                "recommended_tier": str(entry.get("recommended_tier", "fallback")),
                "recommended_use_case": str(
                    entry.get("recommended_use_case") or entry.get("description") or ""
                ),
                "storage_boundary": (
                    str(guidance.get("storage_boundary", "external_vault"))
                    if isinstance(guidance, Mapping)
                    else "external_vault"
                ),
                "ref_template": (
                    str(guidance.get("ref_template", f"secret://{adapter_id}/<scope>/<key_name>"))
                    if isinstance(guidance, Mapping)
                    else f"secret://{adapter_id}/<scope>/<key_name>"
                ),
                "setup_steps": (
                    list(guidance.get("setup_steps", []))
                    if isinstance(guidance, Mapping)
                    and isinstance(guidance.get("setup_steps"), list)
                    else []
                ),
                "verification_command_hint": (
                    guidance.get("verification_command_hint")
                    if isinstance(guidance, Mapping)
                    else None
                ),
                "environment_allowed": env_ok,
                "resolver_registered": adapter_id in registered,
            }
        )
    return options


def build_default_secret_resolver_registry(  # noqa: PLR0913
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    bitwarden_resolver: SecretResolver | None = None,
    os_keyring_resolver: SecretResolver | None = None,
    env_resolver: SecretResolver | None = None,
    extra_resolvers: Sequence[SecretResolver] = (),
) -> SecretResolverRegistry:
    """Build a multi-backend ``SecretResolverRegistry`` governed by ``catalogs/secrets.json``.

    Registers Bitwarden (preferred vault), OS keyring (desktop fast path), ephemeral
    ``local_env`` (shell/CI fast path), plus any additional caller-supplied backends
    (such as OpenBao or Infisical) with zero hardcoded single-backend lock-in.
    """
    resolvers: list[SecretResolver] = [
        bitwarden_resolver if bitwarden_resolver is not None else BitwardenSecretResolver(),
        os_keyring_resolver if os_keyring_resolver is not None else OsKeyringSecretResolver(),
        env_resolver if env_resolver is not None else EnvSecretResolver(),
        *extra_resolvers,
    ]
    return SecretResolverRegistry(resolvers, secrets_catalog=secrets_catalog)
