"""Shared secret-resolver prefixes, timeouts, and CLI status codes."""

from __future__ import annotations

DEFAULT_BITWARDEN_ITEM_PREFIX = "mprovenAI"
DEFAULT_KEYRING_SERVICE_PREFIX = "mprovenAI"
DEFAULT_BITWARDEN_TIMEOUT_SECONDS = 15  # safety-invariant: bounded vault CLI subprocess timeout
_MAX_PREFERENCE_RANK = 999
_CLI_NOT_FOUND_EXIT_CODE = 127
_CLI_TIMEOUT_EXIT_CODE = 124
