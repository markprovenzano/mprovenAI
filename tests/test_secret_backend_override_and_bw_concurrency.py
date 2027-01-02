"""Synthetic regressions for secret_ref_override backend propagation and Bitwarden concurrency."""

from __future__ import annotations

import json
import threading
import time
import unittest
from collections.abc import Sequence
from typing import Any
from unittest.mock import patch

from adapters import secrets as secrets_mod
from adapters.contracts import SecretResolverRegistry, build_model_request_from_catalog
from adapters.model_check_parts.runner import run_model_check
from adapters.onboarding_parts.slots import resolve_model_slot_profile
from adapters.secret_parts.bitwarden import (
    BitwardenCommandResult,
    BitwardenSecretResolver,
    _run_bitwarden_cli,
    clear_cache,
)
from adapters.secret_parts.keyring import OsKeyringSecretResolver
from adapters.transport import GenericCatalogModelAdapter, HttpTransportResponse

_SYNTH_TOKEN = "".join(["synth-kr-tok-", "c" * 16])
_SYNTH_ACCT = "".join(["synth-kr-acct-", "d" * 16])
_SYNTH_EP = "https://api.synth.invalid/accounts/{account_id}/ai/v1"
_SYNTH_OVERRIDE = "secret://os_keyring/workspace/synth_token"
_SYNTH_SLOT_ID = "synth_edge_bw_slot"


def _synth_slot(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "model_id": _SYNTH_SLOT_ID,
        "provider": "synth_edge",
        "adapter_type": "openai_compatible",
        "endpoint_url": _SYNTH_EP,
        "secret_ref": "secret://bitwarden/workspace/synth_token",
        "endpoint_secret_vars": {"account_id": "secret://bitwarden/workspace/synth_acct"},
        "upstream_model": "synth-model-8b",
        "api_path": "/chat/completions",
        "health_paths": ["/models"],
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "privacy_tier": "cloud_zero_retention",
        "max_output_tokens": 256,
        "timeout_seconds": 30,
        "status": "active",
    }
    base.update(overrides)
    return base


def _locked_registry() -> tuple[SecretResolverRegistry, list[list[str]], list[str]]:
    bw_calls: list[list[str]] = []
    kr_calls: list[str] = []

    def bw_runner(args: Sequence[str]) -> BitwardenCommandResult:
        bw_calls.append(list(args))
        return BitwardenCommandResult(1, "", "vault is locked")

    def kr_getter(service: str, account: str) -> str | None:
        kr_calls.append(account)
        vault = {"synth_token": _SYNTH_TOKEN, "synth_acct": _SYNTH_ACCT}
        return vault.get(account) if service.endswith(":workspace") else None

    registry = SecretResolverRegistry(
        [
            BitwardenSecretResolver(command_runner=bw_runner, session_getter=lambda _k: None),
            OsKeyringSecretResolver(keyring_getter=kr_getter),
        ]
    )
    return registry, bw_calls, kr_calls


def _chat_ok() -> HttpTransportResponse:
    usage = {"prompt_tokens": 8, "completion_tokens": 4}
    body = json.dumps({"choices": [{"message": {"content": "{}"}}], "usage": usage})
    return HttpTransportResponse(200, body, {"Content-Type": "application/json"})


class _Recorder:
    """Capture outbound URLs and auth headers for synthetic transports."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.auth: list[str] = []

    def transport(self, url: str, headers: Any, _body: bytes, _t: int) -> HttpTransportResponse:
        self.urls.append(url)
        self.auth.append(str(dict(headers).get("Authorization", "")))
        return _chat_ok()

    def probe(self, url: str, headers: Any, _t: int) -> HttpTransportResponse:
        self.urls.append(url)
        self.auth.append(str(dict(headers).get("Authorization", "")))
        body = json.dumps({"data": [{"id": "synth-model-8b"}]})
        return HttpTransportResponse(200, body, {}, latency_ms=3)

    def assert_keyring_secrets(self, case: unittest.TestCase) -> None:
        case.assertTrue(self.urls)
        case.assertTrue(all(_SYNTH_ACCT in url for url in self.urls))
        case.assertTrue(all(auth == f"Bearer {_SYNTH_TOKEN}" for auth in self.auth))


class TestProofAOsKeyringOverrideWithLockedBitwarden(unittest.TestCase):
    """Override backends reach endpoint_secret_vars across every entry point."""

    def _assert_no_leak(self, payload: Any) -> None:
        dumped = json.dumps(payload, default=str)
        self.assertNotIn(_SYNTH_TOKEN, dumped)
        self.assertNotIn(_SYNTH_ACCT, dumped)

    def test_slot_profile_request_and_invoke_resolve_strictly_from_os_keyring(self) -> None:
        registry, bw_calls, kr_calls = _locked_registry()
        catalog = {"models": [_synth_slot()]}
        effective = resolve_model_slot_profile(
            catalog, _SYNTH_SLOT_ID, secret_ref_override=_SYNTH_OVERRIDE
        )
        self.assertEqual(
            effective["endpoint_secret_vars"],
            {"account_id": "secret://os_keyring/workspace/synth_acct"},
        )
        req = build_model_request_from_catalog(effective, {"step": "ping"})
        rec = _Recorder()
        adapter = GenericCatalogModelAdapter.for_catalog_models(
            catalog, http_transport=rec.transport
        )
        response = adapter.invoke(req, secret_resolver=registry)
        rec.assert_keyring_secrets(self)
        self.assertEqual((bw_calls, sorted(set(kr_calls))), ([], ["synth_acct", "synth_token"]))
        self._assert_no_leak(repr(response))

    def test_probe_endpoint_reachability_override_rewrites_endpoint_vars(self) -> None:
        registry, bw_calls, _kr = _locked_registry()
        rec = _Recorder()
        adapter = GenericCatalogModelAdapter.for_catalog_models({"models": [_synth_slot()]})
        result = adapter.probe_endpoint_reachability(
            _synth_slot(),
            secret_resolver=registry,
            secret_ref_override=_SYNTH_OVERRIDE,
            probe_transport=rec.probe,
        )
        self.assertTrue(result["reachable"], result)
        rec.assert_keyring_secrets(self)
        self.assertEqual(bw_calls, [])
        self._assert_no_leak(result)

    def test_run_model_check_probe_first_resolves_from_os_keyring(self) -> None:
        registry, bw_calls, _kr = _locked_registry()
        rec = _Recorder()
        report = run_model_check(
            _SYNTH_SLOT_ID,
            "Say ok",
            models_catalog={"models": [_synth_slot()]},
            secret_resolver=registry,
            secret_ref_override=_SYNTH_OVERRIDE,
            probe_first=True,
            http_transport=rec.transport,
            probe_transport=rec.probe,
            enable_fault_attribution=False,
        )
        self.assertEqual(report["status"], "ok", report)
        rec.assert_keyring_secrets(self)
        self.assertEqual(bw_calls, [])
        self._assert_no_leak(report)
        locked = run_model_check(
            _SYNTH_SLOT_ID,
            "Say ok",
            models_catalog={"models": [_synth_slot()]},
            secret_resolver=registry,
            http_transport=rec.transport,
            enable_fault_attribution=False,
        )
        self.assertEqual(locked["status"], "error")
        self._assert_no_leak(locked)

    def test_mixed_backends_preserved_and_direct_callers_defended(self) -> None:
        mixed = _synth_slot(
            endpoint_secret_vars={
                "account_id": "secret://local_env/workspace/synth_acct",
                "zone_id": "secret://bitwarden/workspace/synth_zone",
            }
        )
        untouched = resolve_model_slot_profile({"models": [mixed]}, _SYNTH_SLOT_ID)
        self.assertEqual(untouched["endpoint_secret_vars"], mixed["endpoint_secret_vars"])
        overridden = resolve_model_slot_profile(
            {"models": [mixed]}, _SYNTH_SLOT_ID, secret_ref_override=_SYNTH_OVERRIDE
        )
        self.assertEqual(
            overridden["endpoint_secret_vars"],
            {
                "account_id": "secret://local_env/workspace/synth_acct",
                "zone_id": "secret://os_keyring/workspace/synth_zone",
            },
        )
        plain = build_model_request_from_catalog(mixed, {"step": "ping"})
        self.assertEqual(plain.endpoint_secret_vars, mixed["endpoint_secret_vars"])
        pre_overwritten = _synth_slot(secret_ref=_SYNTH_OVERRIDE)
        direct = build_model_request_from_catalog(
            pre_overwritten, {"step": "ping"}, secret_ref_override=_SYNTH_OVERRIDE
        )
        self.assertEqual(
            direct.endpoint_secret_vars,
            {"account_id": "secret://os_keyring/workspace/synth_acct"},
        )

    def test_unset_secret_ref_propagates_override_backend_to_all_endpoint_secret_vars(
        self,
    ) -> None:
        unset = _synth_slot(
            secret_ref=None,
            endpoint_secret_vars={
                "account_id": "secret://bitwarden/workspace/synth_acct",
                "zone_id": "secret://local_env/workspace/synth_zone",
            },
        )
        resolved = resolve_model_slot_profile(
            {"models": [unset]}, _SYNTH_SLOT_ID, secret_ref_override=_SYNTH_OVERRIDE
        )
        self.assertEqual(resolved["secret_ref"], _SYNTH_OVERRIDE)
        self.assertEqual(
            resolved["endpoint_secret_vars"],
            {
                "account_id": "secret://os_keyring/workspace/synth_acct",
                "zone_id": "secret://os_keyring/workspace/synth_zone",
            },
        )


def _proc(stdout: str) -> Any:
    return type("SynthProc", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()


class TestProofBSharedDefaultBitwardenCacheAndLock(unittest.TestCase):
    """Default resolvers share one cache and ``bw`` subprocesses never overlap."""

    def setUp(self) -> None:
        clear_cache()

    def tearDown(self) -> None:
        clear_cache()

    def test_two_default_resolvers_share_cache_and_clear_cleanly(self) -> None:
        calls: list[list[str]] = []

        def spy_run(args: Sequence[str], **_kw: Any) -> Any:
            calls.append(list(args))
            return _proc(json.dumps({"login": {"password": _SYNTH_TOKEN}}))

        ref = "secret://bitwarden/workspace/synth_shared"
        session = {"BW_SESSION": "synth-session"}.get
        with (
            patch.object(secrets_mod.subprocess, "run", spy_run),
            patch.object(secrets_mod.shutil, "which", lambda _n: "bw"),
        ):
            first = BitwardenSecretResolver(session_getter=session)
            second = BitwardenSecretResolver(session_getter=session)
            self.assertEqual(first.resolve(ref).reveal(), _SYNTH_TOKEN)
            self.assertEqual(second.resolve(ref).reveal(), _SYNTH_TOKEN)
            self.assertEqual(len(calls), 1)
            clear_cache()
            second.resolve(ref)
            self.assertEqual(len(calls), 2)
            other = BitwardenSecretResolver(session_getter={"BW_SESSION": "synth-other"}.get)
            other.resolve(ref)
            self.assertEqual(len(calls), 3)

    def test_concurrent_cli_invocations_never_overlap(self) -> None:
        workers = 6
        barrier = threading.Barrier(workers)
        state = {"active": 0, "max": 0, "calls": 0}
        guard = threading.Lock()

        def spy_run(_args: Sequence[str], **_kw: Any) -> Any:
            with guard:
                state["active"] += 1
                state["calls"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(0.02)
            with guard:
                state["active"] -= 1
            return _proc("{}")

        def worker() -> None:
            barrier.wait()
            _run_bitwarden_cli(["status"])

        with (
            patch.object(secrets_mod.subprocess, "run", spy_run),
            patch.object(secrets_mod.shutil, "which", lambda _n: "bw"),
        ):
            threads = [threading.Thread(target=worker) for _ in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual((state["calls"], state["max"]), (workers, 1))


if __name__ == "__main__":
    unittest.main()
