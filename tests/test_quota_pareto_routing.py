"""Pareto viability, Gemini quota buckets, live routing signals, and roadmap rank."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.eval_parts.scoring.pareto import finops_rows, pareto_frontier
from adapters.eval_sweep import summarize_sweep_results
from adapters.model_check_parts.slot_resolution import resolve_slots_with_optional_feedback
from adapters.quota_parts.buckets import derive_bucket_key
from adapters.quota_parts.slot_faults import slot_fault_key

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import select_next_roadmap_slice

_GEMINI_IDS = (
    "cloud_google_gemini_3_5_flash_lite",
    "cloud_google_gemini_3_8_flash",
    "cloud_google_gemini_4_hydrogen",
)
_NOW = datetime(2026, 12, 17, tzinfo=UTC).timestamp()
_FRESH = "2026-12-16T00:00:00Z"
_STALE = "2020-01-01T00:00:00Z"


def _run(slot: str, passed: bool, latency: int, cost: float = 0.0) -> dict[str, Any]:
    agreement = "agreed" if passed else "blocked"
    return {
        "slot_id": slot,
        "status": "ok" if passed else "blocked",
        "agreement_status": agreement,
        "benchmark_passed": passed,
        "latency_ms": latency,
        "estimated_cost_usd": cost,
        "output_tokens": 20,
        "checker_infra": False,
    }


def _model(slot_id: str, bucket: str) -> dict[str, Any]:
    return {
        "model_id": slot_id,
        "provider": f"prov_{slot_id}",
        "upstream_model": f"model-{slot_id}",
        "endpoint_url": "https://api.example.test/v1",
        "secret_ref": "secret://local_env/workspace/example_key",
        "quota_bucket_key": bucket,
        "status": "planned",
        "delegation_tier": "routine_local",
    }


def _feedback(stamp: str) -> dict[str, Any]:
    return {
        "snapshot_at_utc": stamp,
        "slot_outcomes": {
            "speedy": {"pass_rate": 0.99, "health_status": "healthy", "sample_count": 8},
            "steady": {"pass_rate": 0.8, "health_status": "healthy", "sample_count": 8},
            "hot": {"pass_rate": 1.0, "health_status": "healthy", "sample_count": 8},
            "faulted": {"pass_rate": 1.0, "health_status": "healthy", "sample_count": 8},
        },
        "pareto_frontier": ["steady", "hot", "faulted"],
        "domain_scores": {
            "speedy": {"schema_compliance": {"pass_rate": 0.2}},
            "steady": {"schema_compliance": {"pass_rate": 0.95}},
            "hot": {"schema_compliance": {"pass_rate": 0.99}},
            "faulted": {"schema_compliance": {"pass_rate": 0.97}},
        },
    }


def _quota_state() -> dict[str, Any]:
    return {
        "version": 1,
        "buckets": {"bucket-hot": {"cooldown_until": _NOW + 600}},
        "slot_cooldowns": {
            slot_fault_key("bucket-open", "faulted"): {
                "cooldown_until": _NOW + 600,
                "pressure_count": 1,
            }
        },
    }


def _resolve(  # noqa: PLR0913
    models: list[dict[str, Any]],
    *,
    feedback: dict[str, Any] | None = None,
    quota_state: dict[str, Any] | None = None,
    quota_state_path: Path | None = None,
    routing_feedback_path: Path | None = None,
    allow_same_family: bool = False,
) -> tuple[str, str, dict[str, Any]]:
    return resolve_slots_with_optional_feedback(
        drafter_slot_id=None,
        checker_slot_id=None,
        models_catalog={"models": models},
        routers_catalog=None,
        usage_snapshot=None,
        feedback=feedback,
        prefer_distinct_checker=True,
        resolver_kwargs={
            "allowed_model_statuses": ("planned", "active"),
            "goal": {"domain": "schema_compliance"},
        },
        quota_state=quota_state,
        quota_state_path=quota_state_path,
        routing_feedback_path=routing_feedback_path,
        allow_same_family=allow_same_family,
        now=_NOW,
    )


class ParetoViabilityTests(unittest.TestCase):
    def test_frontier_keeps_passing_slots_and_uses_passing_latency(self) -> None:
        runs = [
            _run("accurate", True, 900, 0.02),
            _run("accurate", True, 900, 0.02),
            _run("nimble", True, 200, 0.0),
            _run("nimble", True, 200, 0.0),
            _run("nimble", True, 200, 0.0),
            _run("nimble", True, 200, 0.0),
            _run("nimble", False, 500, 0.0),
            _run("mixed", True, 800, 0.01),
            _run("mixed", True, 1200, 0.01),
            _run("mixed", False, 0, 0.0),
            _run("mixed", False, 0, 0.0),
            _run("timeout", False, 0, 0.0),
            _run("timeout", False, 0, 0.0),
            _run("fast429", True, 4000, 0.0),
        ]
        runs.extend(_run("fast429", False, 356, 0.0) for _ in range(6))
        summary = summarize_sweep_results(runs)
        rows = {row["slot_id"]: row for row in finops_rows(summary, runs)}
        self.assertEqual(rows["mixed"]["median_latency_ms"], 1000.0)
        self.assertLess(rows["fast429"]["pass_rate"], 0.5)
        self.assertEqual(summary["pareto_frontier"], ["accurate", "nimble"])
        self.assertNotIn("timeout", summary["pareto_frontier"])
        self.assertNotIn("fast429", summary["pareto_frontier"])
        self.assertEqual(
            pareto_frontier(
                [
                    {
                        "slot_id": "zero",
                        "pass_rate": 0.0,
                        "median_latency_ms": 0,
                        "estimated_cost_usd": 0,
                    },
                    {
                        "slot_id": "fast",
                        "pass_rate": 0.14,
                        "median_latency_ms": 356,
                        "estimated_cost_usd": 0,
                    },
                    {
                        "slot_id": "solid",
                        "pass_rate": 0.9,
                        "median_latency_ms": 800,
                        "estimated_cost_usd": 0.01,
                    },
                ]
            ),
            ["solid"],
        )


class GeminiQuotaBucketTests(unittest.TestCase):
    def test_gemini_slots_use_distinct_free_tier_buckets(self) -> None:
        shard = json.loads(
            Path("catalogs/models/03_cloud_provider_slots.json").read_text(encoding="utf-8")
        )
        slots = {row["model_id"]: row for row in shard["models"]}
        keys = [slots[slot_id]["quota_bucket_key"] for slot_id in _GEMINI_IDS]
        self.assertEqual(len(set(keys)), 3)
        self.assertEqual(slots["cloud_google_gemini_3_8_flash"]["rpm_limit"], 5)
        self.assertEqual(slots["cloud_google_gemini_4_hydrogen"]["rpm_limit"], 5)
        self.assertEqual(slots["cloud_google_gemini_3_5_flash_lite"]["rpm_limit"], 15)
        buckets = [
            derive_bucket_key(
                provider=slots[slot_id]["provider"],
                endpoint_url=slots[slot_id]["endpoint_url"],
                secret_ref=slots[slot_id]["secret_ref"],
                quota_bucket_key=slots[slot_id]["quota_bucket_key"],
            )
            for slot_id in _GEMINI_IDS
        ]
        self.assertEqual(len(set(buckets)), 3)
        self.assertEqual(len({slots[slot_id]["endpoint_url"] for slot_id in _GEMINI_IDS}), 1)


class LiveRoutingSignalTests(unittest.TestCase):
    def test_selection_skips_cooldowns_and_prefers_pareto_domain_slots(self) -> None:
        models = [
            _model("speedy", "bucket-open"),
            _model("steady", "bucket-open"),
            _model("hot", "bucket-hot"),
            _model("faulted", "bucket-open"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            quota_path = root / "quota_state.json"
            feedback_path = root / "routing_feedback.json"
            quota_path.write_text(json.dumps(_quota_state()), encoding="utf-8")
            feedback_path.write_text(json.dumps(_feedback(_FRESH)), encoding="utf-8")
            drafter, checker, meta = _resolve(
                models,
                quota_state_path=quota_path,
                routing_feedback_path=feedback_path,
            )
        self.assertEqual((drafter, checker), ("steady", "speedy"))
        self.assertTrue(meta["routing_feedback_applied"])
        self.assertTrue(meta["quota_cooldowns_applied"])
        self.assertNotIn("hot", meta["feedback_ranked_candidates"])
        self.assertNotIn("faulted", meta["feedback_ranked_candidates"])

    def test_missing_or_stale_ledgers_fall_back_cleanly(self) -> None:
        models = [_model("speedy", "bucket-open"), _model("steady", "bucket-open")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "absent.json"
            drafter, checker, meta = _resolve(
                models, quota_state_path=missing, routing_feedback_path=missing
            )
            self.assertEqual((drafter, checker), ("speedy", "steady"))
            self.assertFalse(meta["routing_feedback_applied"])
            stale_path = root / "stale.json"
            stale_path.write_text(json.dumps(_feedback(_STALE)), encoding="utf-8")
            stale_drafter, _, stale_meta = _resolve(models, routing_feedback_path=stale_path)
        self.assertEqual(stale_drafter, "speedy")
        self.assertFalse(stale_meta["routing_feedback_applied"])

    def test_bucket_cooldown_skips_a_slot_before_catalog_fallback(self) -> None:
        models = [_model("hot", "bucket-hot"), _model("speedy", "bucket-open")]
        drafter, checker, meta = _resolve(
            models, quota_state=_quota_state(), allow_same_family=True
        )
        self.assertEqual(drafter, "speedy")
        self.assertEqual(checker, "speedy")
        self.assertTrue(meta["quota_cooldowns_applied"])
        self.assertFalse(meta["routing_feedback_applied"])


class RoadmapSyncTests(unittest.TestCase):
    def test_golden_suite_is_archived_and_ranking_leads_with_live_routing(self) -> None:
        forward = json.loads(Path("catalogs/roadmap.json").read_text(encoding="utf-8"))
        completed, completed_err = load_catalog_payload(Path("catalogs/roadmap_completed.json"))
        self.assertIsNone(completed_err)
        assert completed is not None
        open_ids = {item["slice_id"] for item in forward["slices"]}
        archived = {item["slice_id"]: item for item in completed["completed_slices"]}
        self.assertNotIn("golden-eval-benchmark-suite", open_ids)
        golden = archived["golden-eval-benchmark-suite"]
        blob = json.dumps(golden)
        self.assertEqual(golden["pr_ref"], "#118")
        self.assertEqual(golden["merged_commit"], "1d584c4356219a4f3e389e62097486c528672f4f")
        self.assertIn("#117", blob)
        self.assertIn("252b563a7528b142c83b16bd492162b4fe3ec31d", blob)
        self.assertIn("#118", blob)
        selected = select_next_roadmap_slice(Path("."), include_in_progress=True)
        self.assertIn(selected["selected_slice"]["slice_id"], open_ids)
        self.assertIn(
            selected["selected_slice"]["priority_tier"], {"immediate", "near_term", "later"}
        )
        planned = select_next_roadmap_slice(Path("."))
        self.assertEqual(
            planned["selected_slice"]["slice_id"],
            selected["selected_slice"]["slice_id"],
        )


if __name__ == "__main__":
    unittest.main()
