"""Interactive Bitwarden unlock reminder for live CLI commands.

When the active secret backend is the cataloged password manager, ``BW_SESSION`` is
empty, and stdin is a TTY, the reminder offers ``bw unlock --raw`` and holds the
returned session token in the process environment for the current run.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any

from .bitwarden import BitwardenCommandResult

REMINDER = (
    "Bitwarden is locked. Reply y to run `bw unlock --raw` and hold BW_SESSION for this process: "
)
_AUTOMATION_KEYS = ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILD_BUILDID", "PYTEST_CURRENT_TEST")
_FALSE_FLAGS = frozenset({"", "0", "false", "no"})
_BUILTIN_INPUT = input
Notice = Callable[[str], None]
UnlockRunner = Callable[[Sequence[str]], BitwardenCommandResult]


def _flag_is_set(environ: Mapping[str, str], key: str) -> bool:
    """Return True when an automation flag is present and affirmative."""
    return str(environ.get(key) or "").strip().lower() not in _FALSE_FLAGS


def automated_environment(environ: Mapping[str, str]) -> bool:
    """Return True in CI or an active test runner."""
    return any(_flag_is_set(environ, key) for key in _AUTOMATION_KEYS)


def load_secrets_catalog(path: Path) -> dict[str, Any]:
    """Load ``catalogs/secrets.json`` or return an empty object."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return dict(payload) if isinstance(payload, dict) else {}


def password_manager_id(catalog: Mapping[str, Any]) -> str:
    """Return the active password-manager adapter id from the secrets catalog."""
    adapters = catalog.get("adapters")
    if not isinstance(adapters, list):
        return ""
    for entry in adapters:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("adapter_type") == "password_manager" and entry.get("status") == "active":
            return str(entry.get("id") or "").strip()
    return ""


def preferred_backend_id(catalog: Mapping[str, Any]) -> str:
    """Return the lowest-rank active secret backend id."""
    adapters = catalog.get("adapters")
    if not isinstance(adapters, list):
        return ""
    ranked: list[tuple[int, str]] = []
    for entry in adapters:
        if not isinstance(entry, Mapping) or entry.get("status") != "active":
            continue
        raw_rank = entry.get("preference_rank")
        rank = raw_rank if isinstance(raw_rank, int) and not isinstance(raw_rank, bool) else 99
        adapter_id = str(entry.get("id") or "").strip()
        if adapter_id:
            ranked.append((rank, adapter_id))
    if not ranked:
        return ""
    ranked.sort()
    return ranked[0][1]


def selected_backend_id(explicit: str | None, catalog: Mapping[str, Any]) -> str:
    """Return an explicit backend id or the catalog-preferred active backend."""
    cleaned = str(explicit or "").strip()
    return cleaned or preferred_backend_id(catalog)


def should_offer_bitwarden_unlock(
    *,
    secret_backend: str | None,
    no_prompt: bool,
    stdin_is_tty: bool,
    environ: Mapping[str, str],
    secrets_catalog: Mapping[str, Any],
) -> bool:
    """Return True when a live TTY session should offer ``bw unlock --raw``."""
    if no_prompt or not stdin_is_tty or automated_environment(environ):
        return False
    if str(environ.get("BW_SESSION") or "").strip():
        return False
    manager = password_manager_id(secrets_catalog)
    return bool(manager) and selected_backend_id(secret_backend, secrets_catalog) == manager


def run_interactive_unlock(args: Sequence[str]) -> BitwardenCommandResult:
    """Run ``bw unlock --raw`` with the terminal attached and capture stdout only."""
    resolved = shutil.which("bw")
    if resolved is None:
        return BitwardenCommandResult(
            returncode=127,
            stdout="",
            stderr="Bitwarden CLI executable 'bw' is absent from PATH",
        )
    try:
        proc = subprocess.run(
            [resolved, *args],
            stdin=sys.stdin,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            check=False,
            shell=False,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return BitwardenCommandResult(
            returncode=124,
            stdout="",
            stderr=f"Bitwarden unlock invocation failed ({type(exc).__name__})",
        )
    return BitwardenCommandResult(
        returncode=int(proc.returncode),
        stdout=proc.stdout or "",
        stderr="",
    )


def offer_bitwarden_unlock(  # noqa: PLR0913
    *,
    secret_backend: str | None,
    no_prompt: bool,
    stdin_is_tty: bool,
    environ: MutableMapping[str, str],
    secrets_catalog: Mapping[str, Any] | None = None,
    secrets_catalog_path: Path | None = None,
    input_fn: Callable[[str], str] = input,
    command_runner: UnlockRunner | None = None,
    notice: Notice = print,
) -> bool:
    """Offer one unlock prompt and store a session token on ``environ`` when supplied."""
    if input_fn in {input, _BUILTIN_INPUT} and "unittest" in sys.modules:
        return False
    catalog = (
        secrets_catalog
        if secrets_catalog is not None
        else load_secrets_catalog(secrets_catalog_path or Path("catalogs/secrets.json"))
    )
    if not should_offer_bitwarden_unlock(
        secret_backend=secret_backend,
        no_prompt=no_prompt,
        stdin_is_tty=stdin_is_tty,
        environ=environ,
        secrets_catalog=catalog,
    ):
        return False
    answer = input_fn(REMINDER).strip().lower()
    if answer not in {"y", "yes"}:
        return False
    runner = command_runner or run_interactive_unlock
    result = runner(["unlock", "--raw"])
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        notice(
            "Bitwarden unlock finished without a session token. "
            "This process continues with the current environment."
        )
        return False
    environ["BW_SESSION"] = token
    notice("Bitwarden session is held for this process.")
    return True
