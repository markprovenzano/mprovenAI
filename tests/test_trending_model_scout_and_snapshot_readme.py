"""Offline synthetic tests for trending model discovery scout and snapshot README sync."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from adapters.cli import build_unified_cli_parser, run_unified_cli
from adapters.contracts import (
    AdapterTransportError,
    EnvSecretResolver,
    SecretResolver,
    SecretResolverRegistry,
    SecretValue,
)
from adapters.transport import DEFAULT_USER_AGENT, HttpTransportResponse
from adapters.trending_model_scout import (
    discover_trending_models,
    format_trending_models_table,
    save_trending_cache,
)

from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector


def _synth_hf_payload() -> list[dict[str, Any]]:
    return [
        {
            "id": "synth-org/Synth-Nova-14B-Instruct-GGUF",
            "pipeline_tag": "text-generation",
            "trendingScore": 140,
            "downloads": 82000,
            "likes": 620,
            "tags": ["text-generation", "gguf", "apache-2.0"],
            "safetensors": {"total": 14_000_000_000},
        },
        {
            "id": "synth-org/Synth-Titan-70B-Instruct",
            "pipeline_tag": "text-generation",
            "trendingScore": 110,
            "downloads": 45000,
            "likes": 310,
            "tags": ["text-generation"],
        },
        {
            "id": "synth-org/Synth-Cataloged-8B-Instruct",
            "pipeline_tag": "text-generation",
            "trendingScore": 95,
            "downloads": 30000,
            "likes": 210,
            "tags": ["text-generation"],
        },
        {
            "id": "synth-org/Synth-Embed-Small-v2",
            "pipeline_tag": "feature-extraction",
            "trendingScore": 130,
            "downloads": 90000,
            "likes": 400,
            "tags": ["embeddings"],
        },
        {
            "id": "synth-org/Synth-Whisper-Audio-v3",
            "pipeline_tag": "automatic-speech-recognition",
            "trendingScore": 125,
            "downloads": 70000,
            "likes": 250,
            "tags": ["audio"],
        },
        {
            "id": "synth-org/Synth-Mystery-Chat",
            "pipeline_tag": "text-generation",
            "trendingScore": 40,
            "downloads": 5000,
            "likes": 50,
            "tags": ["text-generation"],
        },
    ]


def _synth_ollama_payload() -> dict[str, Any]:
    return {
        "models": [
            {
                "name": "synth-nova:14b",
                "pulls": 55000,
                "details": {"parameter_size": "14B", "family": "synth-nova"},
            },
            {
                "name": "synth-pulse:8b",
                "pulls": 22000,
                "details": {"parameter_size": "8B", "family": "synth-pulse"},
            },
        ]
    }


def _synth_openrouter_payload() -> dict[str, Any]:
    return {
        "data": [
            {
                "id": "synth-org/synth-nova-14b:free",
                "name": "Synth Nova 14B",
                "hugging_face_id": "synth-org/Synth-Nova-14B-Instruct",
                "architecture": {"modality": "text->text"},
                "pricing": {"prompt": "0", "completion": "0"},
                "created": 1_760_000_200,
            },
            {
                "id": "synth-closed/synth-proprietary-99b",
                "name": "Synth Proprietary Paid",
                "architecture": {"modality": "text->text"},
                "pricing": {"prompt": "0.000005", "completion": "0.000015"},
                "created": 1_760_000_300,
            },
            {
                "id": "synth-org/synth-image-diffusion-xl:free",
                "name": "Synth Image Diffusion",
                "architecture": {"modality": "text->image"},
                "pricing": {"prompt": "0", "completion": "0"},
                "created": 1_760_000_100,
            },
        ]
    }


def _seed_synth_warehouse(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE v_model_behavior_dossier (
                slot_id TEXT,
                upstream_model TEXT,
                canonical_lineage TEXT,
                trial_count INTEGER
            );
            """
        )
        conn.execute(
            "INSERT INTO v_model_behavior_dossier VALUES (?, ?, ?, ?)",
            ("synth_slot_pulse", "synth-pulse:8b", "synth-pulse-8b", 12),
        )
        conn.commit()
    finally:
        conn.close()


class _FakeLockedResolver(SecretResolver):
    @property
    def adapter_id(self) -> str:
        return "bitwarden"

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        _ = (secret_ref, environment)
        raise PermissionError("vault session locked")

    def supports_environment(self, environment: str) -> bool:
        return environment == "local"


_HTTP_OK = 200
_HTTP_SERVER_ERR = 500


class _FakeSuccessResolver(SecretResolver):
    def __init__(self, adapter_id: str, token_value: str) -> None:
        self._adapter_id = adapter_id
        self._token_value = token_value
        self.seen_refs: list[str] = []

    @property
    def adapter_id(self) -> str:
        return self._adapter_id

    def resolve(self, secret_ref: str, *, environment: str = "local") -> SecretValue:
        _ = environment
        self.seen_refs.append(secret_ref)
        return SecretValue(self._token_value, ref=secret_ref)

    def supports_environment(self, environment: str) -> bool:
        return environment == "local"


class TestTrendingModelScout(unittest.TestCase):
    """Offline tests covering multi-source scout, auth, cache, filters, warehouse, and CLI."""

    def _make_transport(
        self,
        calls: list[tuple[str, dict[str, str]]],
        *,
        ollama_mode: str = "ok",
        hf_status: int = 200,
        hf_error_token: str | None = None,
    ):
        def _transport(url: str, headers: Mapping[str, str], timeout: int) -> HttpTransportResponse:
            _ = timeout
            calls.append((url, dict(headers)))
            if "huggingface.co" in url:
                if hf_status != _HTTP_OK and headers.get("Authorization"):
                    msg = f"unauthorized token={hf_error_token}" if hf_error_token else "denied"
                    return HttpTransportResponse(status_code=hf_status, body=msg, headers={})
                if hf_status == _HTTP_SERVER_ERR:
                    msg = f"upstream failure {hf_error_token}" if hf_error_token else "server err"
                    return HttpTransportResponse(status_code=_HTTP_SERVER_ERR, body=msg, headers={})
                return HttpTransportResponse(
                    status_code=_HTTP_OK, body=json.dumps(_synth_hf_payload()), headers={}
                )
            if "ollama.com" in url:
                if ollama_mode == "offline":
                    raise AdapterTransportError(
                        "ollama feed unreachable", failure_id="endpoint_unreachable"
                    )
                if ollama_mode == "html":
                    return HttpTransportResponse(
                        status_code=200, body="<html>changed format</html>", headers={}
                    )
                return HttpTransportResponse(
                    status_code=200, body=json.dumps(_synth_ollama_payload()), headers={}
                )
            return HttpTransportResponse(
                status_code=200, body=json.dumps(_synth_openrouter_payload()), headers={}
            )

        return _transport

    def test_multi_source_dedup_vram_modality_catalog_and_warehouse(self) -> None:
        calls: list[tuple[str, dict[str, str]]] = []
        models_cat = {
            "models": [
                {
                    "model_id": "synth_local_cat",
                    "upstream_model": "synth-cataloged:8b",
                    "status": "active",
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "eval_warehouse.sqlite"
            _seed_synth_warehouse(db_path)
            cache_path = root / "trending_models_cache.json"
            report = discover_trending_models(
                workspace_root=Path("."),
                vram_gb=32.0,
                limit=15,
                models_catalog=models_cat,
                onboarding_profiles={"profiles": []},
                analytics_db_path=db_path,
                cache_path=cache_path,
                secret_resolver=SecretResolverRegistry([_FakeLockedResolver()]),
                http_transport=self._make_transport(calls),
                clock=lambda: 10_000.0,
            )
            self.assertFalse(report["catalogs_mutated"])
            self.assertEqual(report["cache_status"], "miss")
            self.assertTrue(report["warehouse_checked"])
            self.assertEqual(len(calls), 3)
            for _url, hdrs in calls:
                self.assertEqual(hdrs.get("User-Agent"), DEFAULT_USER_AGENT)
                self.assertNotIn("Authorization", hdrs)

            by_id = {row["canonical_id"]: row for row in report["candidates"]}
            self.assertIn("synth-nova-14b", by_id)
            nova = by_id["synth-nova-14b"]
            self.assertEqual(nova["sources"], ["huggingface", "ollama", "openrouter"])
            self.assertEqual(nova["estimated_params_b"], 14.0)
            self.assertEqual(nova["estimated_vram_gb"], 9.4)
            self.assertTrue(nova["vram_fit_local"])
            self.assertEqual(nova["modality"], "chat")
            self.assertFalse(nova["already_in_catalog"])
            self.assertFalse(nova["already_evaluated_in_warehouse"])
            self.assertEqual(report["candidates"][0]["canonical_id"], "synth-nova-14b")

            self.assertIn("synth-pulse-8b", by_id)
            self.assertTrue(by_id["synth-pulse-8b"]["already_evaluated_in_warehouse"])
            self.assertIn("synth-mystery", by_id)
            self.assertIsNone(by_id["synth-mystery"]["estimated_params_b"])
            self.assertFalse(by_id["synth-mystery"]["vram_fit_local"])

            self.assertNotIn("synth-titan-70b", by_id)
            self.assertNotIn("synth-cataloged-8b", by_id)
            self.assertNotIn("synth-proprietary-99b", by_id)
            self.assertEqual(report["excluded_counts"]["over_vram"], 1)
            self.assertEqual(report["excluded_counts"]["already_in_catalog"], 1)
            self.assertEqual(report["excluded_counts"]["non_chat_modality"], 3)
            self.assertEqual(
                report["excluded_non_chat_by_modality"],
                {"audio_stt": 1, "embeddings": 1, "image_video": 1},
            )

    def test_24h_cache_hit_refresh_and_env_warehouse_override(self) -> None:
        calls: list[tuple[str, dict[str, str]]] = []
        models_cat = {
            "models": [
                {
                    "model_id": "synth_local_cat",
                    "upstream_model": "synth-cataloged:8b",
                    "status": "active",
                }
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "eval_warehouse.sqlite"
            _seed_synth_warehouse(db_path)
            cache_path = root / "trending_models_cache.json"
            discover_trending_models(
                workspace_root=Path("."),
                vram_gb=32.0,
                models_catalog=models_cat,
                onboarding_profiles={"profiles": []},
                analytics_db_path=db_path,
                cache_path=cache_path,
                secret_resolver=SecretResolverRegistry([_FakeLockedResolver()]),
                http_transport=self._make_transport(calls),
                clock=lambda: 10_000.0,
            )
            cached_48 = discover_trending_models(
                workspace_root=Path("."),
                vram_gb=48.0,
                include_cataloged=True,
                models_catalog=models_cat,
                onboarding_profiles={"profiles": []},
                analytics_db_path=db_path,
                cache_path=cache_path,
                http_transport=self._make_transport(calls),
                clock=lambda: 13_600.0,
            )
            self.assertEqual(cached_48["cache_status"], "hit")
            self.assertEqual(len(calls), 3)
            ids_48 = {row["canonical_id"]: row for row in cached_48["candidates"]}
            self.assertIn("synth-titan-70b", ids_48)
            self.assertTrue(ids_48["synth-titan-70b"]["vram_fit_local"])
            self.assertIn("synth-cataloged-8b", ids_48)
            self.assertTrue(ids_48["synth-cataloged-8b"]["already_in_catalog"])

            refreshed = discover_trending_models(
                workspace_root=Path("."),
                vram_gb=32.0,
                refresh=True,
                models_catalog=models_cat,
                onboarding_profiles={"profiles": []},
                cache_path=cache_path,
                secret_resolver=SecretResolverRegistry([_FakeLockedResolver()]),
                http_transport=self._make_transport(calls),
                clock=lambda: 13_700.0,
            )
            self.assertEqual(refreshed["cache_status"], "refreshed")
            self.assertFalse(refreshed["warehouse_checked"])
            self.assertEqual(len(calls), 6)

            with patch.dict(os.environ, {"MPROVEN_ANALYTICS_DB_PATH": str(db_path)}):
                env_report = discover_trending_models(
                    workspace_root=Path("."),
                    cache_path=cache_path,
                    models_catalog=models_cat,
                    onboarding_profiles={"profiles": []},
                    clock=lambda: 13_800.0,
                )
            self.assertTrue(env_report["warehouse_checked"])

    def test_hf_secret_auth_scrubbing_and_ollama_graceful_skip(self) -> None:
        synth_token = "".join(["hf_synth_", "a" * 24])
        calls: list[tuple[str, dict[str, str]]] = []
        env_res = EnvSecretResolver(env_getter=lambda _k: synth_token)
        bw_res = _FakeSuccessResolver("bitwarden", synth_token)
        registry = SecretResolverRegistry([bw_res, env_res])

        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache.json"
            ok_report = discover_trending_models(
                workspace_root=Path("."),
                preferred_secret_backend="local_env",
                secret_resolver=registry,
                models_catalog={"models": []},
                onboarding_profiles={"profiles": []},
                cache_path=cache_path,
                http_transport=self._make_transport(calls, ollama_mode="offline"),
                clock=lambda: 5000.0,
            )
            hf_calls = [hdrs for url, hdrs in calls if "huggingface.co" in url]
            other_calls = [hdrs for url, hdrs in calls if "huggingface.co" not in url]
            self.assertEqual(hf_calls[0].get("Authorization"), f"Bearer {synth_token}")
            self.assertTrue(all("Authorization" not in h for h in other_calls))
            src_by_name = {s["source"]: s for s in ok_report["sources"]}
            self.assertEqual(src_by_name["huggingface"]["auth_mode"], "authenticated")
            self.assertEqual(src_by_name["huggingface"]["secret_backend"], "local_env")
            self.assertEqual(src_by_name["ollama"]["status"], "skipped")
            self.assertNotIn(synth_token, json.dumps(ok_report))
            self.assertNotIn(synth_token, cache_path.read_text(encoding="utf-8"))

            # Error path scrubs resolved token and handles HTML Ollama format change
            err_calls: list[tuple[str, dict[str, str]]] = []
            err_report = discover_trending_models(
                workspace_root=Path("."),
                secret_resolver=registry,
                models_catalog={"models": []},
                onboarding_profiles={"profiles": []},
                http_transport=self._make_transport(
                    err_calls, ollama_mode="html", hf_status=500, hf_error_token=synth_token
                ),
                clock=lambda: 6000.0,
            )
            self.assertNotIn(synth_token, json.dumps(err_report))
            self.assertIn("[REDACTED_SECRET]", json.dumps(err_report))
            err_sources = {s["source"]: s for s in err_report["sources"]}
            self.assertEqual(err_sources["ollama"]["status"], "skipped")
            self.assertEqual(err_sources["openrouter"]["status"], "ok")

            # Cache write rejects paths under catalogs/
            with self.assertRaises(ValueError):
                save_trending_cache(Path("catalogs/trending_models_cache.json"), {"version": 1})

    def test_cli_discover_trending_plain_english_and_json_output(self) -> None:
        parser = build_unified_cli_parser()
        parsed = parser.parse_args(
            [
                "discover-trending",
                "--vram-gb",
                "24",
                "--limit",
                "5",
                "--refresh",
                "--include-cataloged",
                "--secret-backend",
                "local_env",
                "--no-prompt",
                "--json",
            ]
        )
        self.assertEqual(parsed.verb, "discover-trending")
        self.assertEqual(parsed.vram_gb, 24.0)
        self.assertEqual(parsed.limit, 5)
        self.assertTrue(parsed.refresh and parsed.include_cataloged and parsed.no_prompt)

        fake_report = {
            "status": "ok",
            "cache_status": "miss",
            "vram_gb": 32.0,
            "sources": [{"source": "huggingface", "status": "ok", "count": 1}],
            "excluded_counts": {"non_chat_modality": 0, "over_vram": 0, "already_in_catalog": 0},
            "candidates": [
                {
                    "canonical_id": "synth-nova-14-b",
                    "sources": ["huggingface", "ollama"],
                    "estimated_params_b": 14.0,
                    "estimated_vram_gb": 9.4,
                    "vram_fit_local": True,
                    "already_in_catalog": False,
                    "already_evaluated_in_warehouse": False,
                    "popularity_signal": {"score": 1.95, "source_count": 2, "by_source": {}},
                }
            ],
            "catalogs_mutated": False,
        }
        table_text = format_trending_models_table(fake_report)
        self.assertIn("synth-nova-14-b", table_text)
        self.assertIn("Catalogs mutated: False", table_text)
        self.assertEqual(negative_framing_detector(table_text), [])
        self.assertEqual(stateful_drift_detector(table_text), [])

        with patch(
            "adapters.trending_model_scout.discover_trending_models", return_value=fake_report
        ):
            buf_plain = io.StringIO()
            with redirect_stdout(buf_plain):
                rc_plain = run_unified_cli(["discover-trending", "--no-prompt"])
            self.assertEqual(rc_plain, 0)
            self.assertIn("Catalogs mutated: False", buf_plain.getvalue())
            self.assertIn("synth-nova-14-b", buf_plain.getvalue())

            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc_json = run_unified_cli(["discover-trending", "--no-prompt", "--json"])
            self.assertEqual(rc_json, 0)
            emitted = json.loads(buf_json.getvalue())
            self.assertFalse(emitted["catalogs_mutated"])
            self.assertEqual(emitted["candidates"][0]["canonical_id"], "synth-nova-14-b")

    def test_sync_public_snapshot_workflow_runs_reflect_readme_and_stages_readme(self) -> None:
        wf_text = Path(".github/workflows/sync-public-snapshot.yml").read_text(encoding="utf-8")
        export_idx = wf_text.find("python -m adapters.eval_sweep")
        reflect_idx = wf_text.find("python -m mprovenAI.harness.reflect_readme")
        self.assertGreater(export_idx, -1)
        self.assertGreater(reflect_idx, export_idx)
        self.assertIn("README.md", wf_text)
        self.assertIn("git add docs/public_snapshot.json README.md", wf_text)

        snap = json.loads(Path("docs/public_snapshot.json").read_text(encoding="utf-8"))
        readme = Path("README.md").read_text(encoding="utf-8")
        self.assertIn(f"commit `{snap['commit_sha']}`", readme)
        self.assertIn(f"{snap['ci_surface']['unit_test_count']} unit tests", readme)


if __name__ == "__main__":
    unittest.main()
