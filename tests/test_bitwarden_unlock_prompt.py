"""Interactive Bitwarden unlock reminder for live CLI commands."""

from __future__ import annotations

import unittest

from adapters.secret_parts.bitwarden import BitwardenCommandResult
from adapters.secret_parts.unlock_prompt import offer_bitwarden_unlock

_CATALOG = {
    "adapters": [
        {
            "id": "bitwarden",
            "adapter_type": "password_manager",
            "status": "active",
            "preference_rank": 1,
        },
        {
            "id": "os_keyring",
            "adapter_type": "os_keyring",
            "status": "active",
            "preference_rank": 2,
        },
    ]
}


class BitwardenUnlockPromptTests(unittest.TestCase):
    def _offer(self, **overrides: object) -> tuple[bool, dict[str, str], list[list[str]]]:
        calls: list[list[str]] = []
        environ = dict(overrides.pop("environ", {}))  # type: ignore[call-overload]

        def _runner(args: object) -> BitwardenCommandResult:
            calls.append([str(item) for item in args])  # type: ignore[attr-defined]
            return BitwardenCommandResult(0, "session-token\n", "")

        kwargs = {
            "secret_backend": None,
            "no_prompt": False,
            "stdin_is_tty": True,
            "environ": environ,
            "secrets_catalog": _CATALOG,
            "input_fn": lambda _prompt: "y",
            "command_runner": _runner,
            "notice": lambda _message: None,
        }
        kwargs.update(overrides)
        unlocked = offer_bitwarden_unlock(**kwargs)  # type: ignore[arg-type]
        return unlocked, environ, calls

    def test_tty_prompt_holds_session_in_the_process_environment(self) -> None:
        unlocked, environ, calls = self._offer()
        self.assertTrue(unlocked)
        self.assertEqual(environ["BW_SESSION"], "session-token")
        self.assertEqual(calls, [["unlock", "--raw"]])

    def test_decline_leaves_the_environment_without_a_session(self) -> None:
        unlocked, environ, calls = self._offer(input_fn=lambda _prompt: "n")
        self.assertFalse(unlocked)
        self.assertNotIn("BW_SESSION", environ)
        self.assertEqual(calls, [])

    def test_non_tty_skips_the_prompt(self) -> None:
        unlocked, _environ, calls = self._offer(stdin_is_tty=False)
        self.assertFalse(unlocked)
        self.assertEqual(calls, [])

    def test_ci_and_no_prompt_and_existing_session_skip(self) -> None:
        ci, _env, ci_calls = self._offer(environ={"CI": "true"})
        quiet, _env2, quiet_calls = self._offer(no_prompt=True)
        ready, environ, ready_calls = self._offer(environ={"BW_SESSION": "already"})
        other, _env3, other_calls = self._offer(secret_backend="os_keyring")
        self.assertFalse(any((ci, quiet, ready, other)))
        self.assertEqual(ci_calls + quiet_calls + ready_calls + other_calls, [])
        self.assertEqual(environ["BW_SESSION"], "already")
