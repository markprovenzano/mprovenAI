"""Adaptive quota governor, header capture, persistence, and roadmap ranking."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from adapters.contracts import ModelInvocationRequest
from adapters.quota import (
    format_quota_governor_lines,
    register_quota_observation_hook,
    reset_shared_governor,
)
from adapters.quota_parts.buckets import derive_bucket_key
from adapters.quota_parts.governor import QuotaGovernor
from adapters.quota_parts.headers import parse_quota_headers
from adapters.quota_parts.hooks import clear_quota_observation_hooks
from adapters.quota_parts.policy import AimdPolicy, clear_policy_cache, load_active_aimd_policy
from adapters.transport import urllib_http_transport
from adapters.transport_parts.constants import HttpTransportResponse
from adapters.transport_parts.invoke_flow import invoke

from mprovenAI.harness.runtime_policy import scan_payload_sensitive_data, select_next_roadmap_slice

_PATTERNS = ("x-ratelimit-remaining-*", "x-ratelimit-reset-*", "retry-after")
_SECRET = "secret://local_env/scope/supersecretkey"
_EMAIL = "person@example.com"


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        self.slept.append(delay)
        self.now += delay


def _policy() -> AimdPolicy:
    return AimdPolicy(1, 0.5, 1, 4, 30, _PATTERNS)


def _governor(path: Path, clock: _Clock) -> QuotaGovernor:
    return QuotaGovernor(_policy(), state_path=path, clock=clock, sleeper=clock.sleep)


def _request(**overrides: object) -> ModelInvocationRequest:
    payload: dict[str, object] = {
        "model_id": "slot-a",
        "adapter_type": "openai_compatible",
        "projected_slice": {"phase": "INIT"},
        "projected_prompt": "{}",
        "endpoint_url": "https://api.example.test/v1",
        "provider": "provider-a",
        "rpm_limit": 30,
        "tpm_limit": 1000,
    }
    payload.update(overrides)
    return ModelInvocationRequest(**payload)  # type: ignore[arg-type]


class _Adapter:
    def __init__(self, transport: object) -> None:
        self._supported_adapter_types = frozenset({"openai_compatible"})
        self._http_transport = transport

    def build_request_url(self, request: ModelInvocationRequest) -> str:
        return str(request.endpoint_url)

    def build_request_headers(
        self, request: ModelInvocationRequest, secret_resolver: object = None
    ) -> dict[str, str]:
        del request, secret_resolver
        return {"Content-Type": "application/json"}

    def build_request_payload(self, request: ModelInvocationRequest) -> dict[str, str]:
        return {"model": request.model_id}

    def parse_response_body(self, raw_body: str) -> tuple[dict[str, str], int, int, str]:
        del raw_body
        return {"phase_delta": "ok"}, 3, 4, "ok"


def _chat_body() -> str:
    return json.dumps(
        {
            "choices": [{"message": {"content": json.dumps({"phase_delta": "ok"})}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4},
        }
    )


class HeaderCaptureTests(unittest.TestCase):
    def tearDown(self) -> None:
        clear_policy_cache()
        reset_shared_governor(None)

    def test_live_headers_on_success_and_errors(self) -> None:
        policy = load_active_aimd_policy()
        self.assertIsNotNone(policy)
        assert policy is not None
        self.assertIn("retry-after", policy.header_name_patterns)

        class _Resp:
            status = 200
            headers = {
                "X-RateLimit-Remaining-Requests": "9",
                "X-RateLimit-Remaining-Tokens": "80",
                "X-RateLimit-Reset-Requests": "12",
                "Authorization": "Bearer " + ("A" * 24),
            }

            def read(self) -> bytes:
                return b'{"ok":true}'

            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        with patch("adapters.transport.urllib_request.urlopen", return_value=_Resp()):
            ok = urllib_http_transport("https://api.example.test/v1", {}, b"{}", 5)
        self.assertEqual(ok.quota_headers["X-RateLimit-Remaining-Requests"], "9")
        self.assertNotIn("Authorization", {key.lower() for key in ok.quota_headers})

        message = EmailMessage()
        message["Retry-After"] = "4"
        message["X-RateLimit-Remaining-Requests"] = "0"
        error = HTTPError("https://api.example.test/v1", 429, "limited", message, BytesIO(b"{}"))
        with patch("adapters.transport.urllib_request.urlopen", side_effect=error):
            limited = urllib_http_transport("https://api.example.test/v1", {}, b"{}", 5)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.quota_headers["Retry-After"], "4")

        unavailable = HTTPError(
            "https://api.example.test/v1",
            503,
            "busy",
            message,
            BytesIO(b"{}"),
        )
        with patch("adapters.transport.urllib_request.urlopen", side_effect=unavailable):
            burst = urllib_http_transport("https://api.example.test/v1", {}, b"{}", 5)
        self.assertEqual(burst.status_code, 503)
        parsed = parse_quota_headers(burst.headers, _PATTERNS)
        self.assertEqual(parsed["quota_source"], "provider_header")
        self.assertEqual(parsed["retry_after_seconds"], 4)

    def test_invoke_tags_provider_header_and_catalog_fallback(self) -> None:
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            governor = _governor(Path(tmp) / "quota_state.json", clock)
            reset_shared_governor(governor)

            def transport(
                _url: str, _headers: object, _body: bytes, _timeout: int
            ) -> HttpTransportResponse:
                return HttpTransportResponse(
                    200,
                    _chat_body(),
                    {"X-RateLimit-Remaining-Requests": "6", "Retry-After": "0"},
                    5,
                )

            response = invoke(_Adapter(transport), _request())
            self.assertEqual(response.quota_observation["quota_source"], "provider_header")  # type: ignore[index]
            self.assertEqual(response.quota_observation["remaining_requests"], 6)  # type: ignore[index]

            def bare(
                _url: str, _headers: object, _body: bytes, _timeout: int
            ) -> HttpTransportResponse:
                return HttpTransportResponse(200, _chat_body(), {}, 5)

            fallback = invoke(
                _Adapter(bare), _request(provider="provider-b", rpm_limit=1, tpm_limit=10)
            )
            self.assertEqual(fallback.quota_observation["quota_source"], "catalog_fallback")  # type: ignore[index]
            self.assertGreaterEqual(governor.status()["active_buckets"], 2)
        reset_shared_governor(None)


class GovernorBehaviorTests(unittest.TestCase):
    def tearDown(self) -> None:
        clear_quota_observation_hooks()
        reset_shared_governor(None)

    def test_catalog_fallback_aimd_isolation_and_persistence(self) -> None:
        clock = _Clock()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quota_state.json"
            governor = _governor(path, clock)
            primary = derive_bucket_key(
                provider="provider-a",
                endpoint_url="https://api.example.test/v1",
                secret_ref=_SECRET,
                quota_bucket_key=None,
            )
            other = derive_bucket_key(
                provider="provider-b",
                endpoint_url="https://other.example.test/v1",
                secret_ref="secret://local_env/scope/other",
                quota_bucket_key=None,
            )
            explicit = derive_bucket_key(
                provider="provider-a",
                endpoint_url="https://api.example.test/v1",
                secret_ref=_SECRET,
                quota_bucket_key=_EMAIL,
            )
            self.assertNotIn(_SECRET, primary)
            self.assertNotIn(_EMAIL, explicit)
            self.assertNotEqual(primary, other)
            fallback = {"quota_source": "catalog_fallback", "retry_after_seconds": None}
            governor.acquire(primary, rpm_limit=1, tpm_limit=10)
            governor.record_success(primary, fallback, rpm_limit=1, tpm_limit=10)
            governor.release(primary)
            governor.add_tokens(primary, 10)
            before = len(clock.slept)
            governor.acquire(primary, rpm_limit=1, tpm_limit=10)
            governor.release(primary)
            self.assertGreater(len(clock.slept), before)

            for _ in range(3):
                governor.acquire(primary, rpm_limit=None, tpm_limit=None)
                governor.record_success(
                    primary, {"quota_source": "provider_header"}, rpm_limit=None, tpm_limit=None
                )
                governor.release(primary)
            grown = governor.status()["buckets"][0]["concurrency"]
            self.assertGreater(grown, 1)
            governor.record_pressure(
                primary,
                {
                    "quota_source": "provider_header",
                    "retry_after_seconds": 8,
                    "remaining_requests": 0,
                },
                rpm_limit=None,
                tpm_limit=None,
            )
            pressured = next(
                item for item in governor.status()["buckets"] if item["bucket_key"] == primary
            )
            self.assertLess(pressured["concurrency"], grown)
            self.assertGreater(pressured["cooldown_seconds"], 0)
            governor.acquire(other, rpm_limit=None, tpm_limit=None)
            governor.release(other)
            untouched = next(
                item for item in governor.status()["buckets"] if item["bucket_key"] == other
            )
            self.assertEqual(untouched["concurrency"], 1)
            self.assertEqual(untouched["pressure_count"], 0)

            reloaded = QuotaGovernor(_policy(), state_path=path, clock=clock, sleeper=clock.sleep)
            restored = next(
                item for item in reloaded.status()["buckets"] if item["bucket_key"] == primary
            )
            self.assertEqual(restored["concurrency"], pressured["concurrency"])
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(_SECRET, text)
            self.assertNotIn(_EMAIL, text)
            self.assertNotIn("supersecretkey", text)
            self.assertEqual(scan_payload_sensitive_data(json.loads(text)), [])
            self.assertFalse(path.with_name(path.name + ".tmp").exists())
            card = "\n".join(format_quota_governor_lines(reloaded.status()))
            self.assertIn("Quota governor:", card)
            self.assertIn("provider_header", card)

    def test_permit_blocks_until_release_and_hook_stays_redacted(self) -> None:
        seen: list[object] = []

        class _Hook:
            @staticmethod
            def publish_quota_observation(observation: object) -> None:
                seen.append(observation)

        register_quota_observation_hook(_Hook())
        with tempfile.TemporaryDirectory() as tmp:
            governor = QuotaGovernor(
                _policy(),
                state_path=Path(tmp) / "quota_state.json",
            )
            key = derive_bucket_key(
                provider="provider-a",
                endpoint_url="https://api.example.test/v1",
                secret_ref=None,
                quota_bucket_key=None,
            )
            governor.acquire(key, rpm_limit=None, tpm_limit=None)
            done = threading.Event()

            def _second() -> None:
                governor.acquire(key, rpm_limit=None, tpm_limit=None)
                done.set()
                governor.release(key)

            worker = threading.Thread(target=_second)
            worker.start()
            self.assertFalse(done.wait(0.1))
            governor.release(key)
            self.assertTrue(done.wait(2))
            worker.join(timeout=2)
            governor.record_success(
                key,
                {"quota_source": "catalog_fallback", "note": _EMAIL},
                rpm_limit=None,
                tpm_limit=None,
            )
        self.assertTrue(seen)
        self.assertNotIn(_EMAIL, json.dumps(seen))


class RoadmapArchiveTests(unittest.TestCase):
    def test_claim_archived_and_quota_ranks_first(self) -> None:
        roadmap = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        completed = json.loads(Path("catalogs/roadmap_completed.json").read_text(encoding="utf-8"))
        forward = {entry["slice_id"]: entry for entry in roadmap["slices"]}
        archived = {entry["slice_id"]: entry for entry in completed["completed_slices"]}
        self.assertNotIn("claim-vs-execution-verification", forward)
        claim = archived["claim-vs-execution-verification"]
        self.assertEqual((claim["status"], claim["pr_ref"]), ("completed", "#115"))
        self.assertIn("abebbe2", claim["merged_commit"])
        self.assertNotIn("adaptive-quota-and-concurrency-governor", forward)
        quota = archived["adaptive-quota-and-concurrency-governor"]
        self.assertEqual((quota["status"], quota["pr_ref"]), ("completed", "#116"))
        self.assertIn("e04afd7", quota["merged_commit"])
        selected = select_next_roadmap_slice(Path("."), include_in_progress=True)
        self.assertEqual(
            selected["selected_slice"]["slice_id"],
            "cli-simplification-model-health-and-contract-export",
        )
        ranked = [item["slice_id"] for item in selected["ranked_slices"]]
        self.assertEqual(
            ranked[:3],
            [
                "cli-simplification-model-health-and-contract-export",
                "notebooklm-catalog-population-and-gap-discovery",
                "thin-local-ui-and-edge-bridge",
            ],
        )
        planned = select_next_roadmap_slice(Path("."))
        self.assertEqual(
            planned["selected_slice"]["slice_id"],
            "notebooklm-catalog-population-and-gap-discovery",
        )
