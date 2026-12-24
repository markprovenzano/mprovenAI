"""Disagreeable-review, crawl-trust, multi-source, and gate-ratchet payload checks."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.gate_ratchet_canaries import evaluate_gate_ratchet_canaries
from mprovenAI.harness.gate_runners import ROUTERS_CATALOG_PATH
from mprovenAI.harness.gate_runners.scope_and_text import _load_json_object, _run_sample_cases
from mprovenAI.harness.gates import (
    build_gate_ratchet_record,
    evaluate_gate_ratchet,
    gate_ratchet_check,
)

DISAGREEABLE_MARKERS = {"challenge", "second_opinion", "adversarial_review"}


CRAWL_TRUST_MARKERS = {"source_url", "fetched_at", "content_hash"}


REQUIRED_SOURCE_FIELDS = {"source_id", "order", "content"}


def load_router_ids(path: Path = ROUTERS_CATALOG_PATH) -> set[str]:
    """Defensively load cataloged router identifiers from ``catalogs/routers.json``."""
    data, load_error = _load_json_object(path)
    if load_error is not None or data is None:
        return set()
    routers = data.get("routers")
    if not isinstance(routers, list):
        return set()
    return {
        entry["router_id"].strip()
        for entry in routers
        if isinstance(entry, dict)
        and isinstance(entry.get("router_id"), str)
        and entry["router_id"].strip()
    }


def disagreeable_harness_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a candidate claim lacks an adversarial challenge marker."""
    has_marker = any(marker in payload for marker in DISAGREEABLE_MARKERS)
    has_claim = "claim" in payload or "output" in payload
    return has_claim and not has_marker


def disagreeable_crawl_check(payload: dict[str, Any]) -> bool:
    """Return True (hit) when a crawled source lacks required trust markers."""
    has_source = "source" in payload or "url" in payload
    has_markers = all(marker in payload for marker in CRAWL_TRUST_MARKERS)
    return has_source and not has_markers


def _valid_source_item(src: Any) -> bool:
    """Verify one multi-source entry has non-blank identifiers, content, and integer order."""
    if not isinstance(src, dict) or not all(field in src for field in REQUIRED_SOURCE_FIELDS):
        return False
    sid = src.get("source_id")
    content = src.get("content")
    order = src.get("order")
    return (
        isinstance(sid, str)
        and bool(sid.strip())
        and isinstance(content, str)
        and bool(content.strip())
        and isinstance(order, int)
        and not isinstance(order, bool)
    )


def multi_source_pipeline_check(
    payload: dict[str, Any],
    routers_path: Path = ROUTERS_CATALOG_PATH,
) -> bool:
    """Return True (hit) when a multi-source payload fails validation against ``routers.json``."""
    sources = payload.get("sources")
    if not isinstance(sources, list) or not sources:
        return True
    if not all(_valid_source_item(src) for src in sources):
        return True
    orders = [src["order"] for src in sources]
    if orders != list(range(len(sources))):
        return True
    catalog = load_router_ids(routers_path)
    for key in ("router", "routing_layer"):
        if key in payload:
            val = payload[key]
            if not isinstance(val, str) or not val.strip() or val not in catalog:
                return True
    return False


def gate_ratchet_review_check(record: dict[str, Any]) -> bool:
    """Return True (hit) when a gate-ratchet review record fails deterministic validation."""
    return bool(gate_ratchet_check(record))


def _run_disagreeable_harness_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for disagreeable_harness_check."""
    return _run_sample_cases(
        "disagreeable_harness_check",
        disagreeable_harness_check,
        [("clean", {"claim": "the change is safe", "challenge": "review the edge case"})],
        [
            ("missing challenge", {"claim": "the change is safe"}),
            ("empty output", {"output": "done"}),
        ],
    )


def _run_disagreeable_crawl_gate(
    _gate: Mapping[str, Any],
    _base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for disagreeable_crawl_check."""
    clean = {
        "source": "https://example.com/doc",
        "source_url": "https://example.com/doc",
        "fetched_at": "2026-12-04T00:00:00Z",
        "content_hash": "abc123",
    }
    return _run_sample_cases(
        "disagreeable_crawl_check",
        disagreeable_crawl_check,
        [("clean", clean)],
        [
            ("missing markers", {"source": "https://example.com/doc"}),
            (
                "partial markers",
                {"source": "https://example.com/doc", "source_url": "https://example.com/doc"},
            ),
        ],
    )


def _run_multi_source_pipeline_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for multi_source_pipeline_check against catalogs/routers.json."""
    catalog_ref = gate.get("catalog_ref", str(ROUTERS_CATALOG_PATH))
    routers_path = base_dir / (
        catalog_ref
        if isinstance(catalog_ref, str) and catalog_ref.strip()
        else str(ROUTERS_CATALOG_PATH)
    )
    clean: dict[str, Any] = {
        "sources": [
            {"source_id": "a", "order": 0, "content": "first"},
            {"source_id": "b", "order": 1, "content": "second"},
        ]
    }
    router_ids = sorted(load_router_ids(routers_path))
    clean_router = {**clean, "router": router_ids[0] if router_ids else ""}
    dirty_cases: list[tuple[str, dict[str, Any]]] = [
        ("missing sources", {}),
        ("empty sources", {"sources": []}),
        ("sources not list", {"sources": "invalid"}),
        ("missing fields", {"sources": [{"source_id": "a", "content": "first"}]}),
        ("empty source_id", {"sources": [{"source_id": "", "order": 0, "content": "first"}]}),
        ("empty content", {"sources": [{"source_id": "a", "order": 0, "content": ""}]}),
        ("boolean order", {"sources": [{"source_id": "a", "order": True, "content": "first"}]}),
        ("non-int order", {"sources": [{"source_id": "a", "order": "0", "content": "first"}]}),
        (
            "unordered",
            {
                "sources": [
                    {"source_id": "a", "order": 1, "content": "first"},
                    {"source_id": "b", "order": 0, "content": "second"},
                ]
            },
        ),
        ("blank router", {**clean, "router": ""}),
        ("uncataloged router", {**clean, "router": "uncataloged-router"}),
    ]
    return _run_sample_cases(
        "multi_source_pipeline_check",
        lambda sample: multi_source_pipeline_check(sample, routers_path=routers_path),
        [("clean", clean), ("clean router", clean_router)],
        dirty_cases,
    )


def _run_ratchet_canary_catalog_checks(
    gate: Mapping[str, Any],
    base_dir: Path,
) -> bool:
    """Verify declared ``gate_ratchet_canaries`` clear shadow evaluation against golden traces."""
    policy = gate.get("ratchet_canary_policy")
    if not isinstance(policy, Mapping):
        return False
    bench_rel = str(policy.get("eval_benchmarks_catalog") or "catalogs/eval_benchmarks.json")
    golden_rel = str(
        policy.get("golden_trajectories_catalog") or "catalogs/golden_trajectories.json"
    )
    bench_data, bench_err = _load_json_object(base_dir / bench_rel)
    if bench_err is not None or bench_data is None:
        return False
    canaries = bench_data.get("gate_ratchet_canaries")
    if not isinstance(canaries, list) or not canaries:
        return False
    golden_data, _ = _load_json_object(base_dir / golden_rel)
    golden_trajs = (
        golden_data.get("trajectories", [])
        if isinstance(golden_data, Mapping) and isinstance(golden_data.get("trajectories"), list)
        else []
    )
    min_pass = int(policy.get("min_pass_fixtures", 1))
    min_fail = int(policy.get("min_fail_fixtures", 1))
    hits_found = False
    for entry in canaries:
        if not isinstance(entry, Mapping) or entry.get("status", "active") != "active":
            continue
        cid = str(entry.get("canary_id") or entry.get("target_gate") or "canary")
        cand = entry.get("candidate_gate")
        candidate_gate = (
            dict(cand)
            if isinstance(cand, Mapping)
            else {
                "check_id": entry.get("target_gate"),
                "gate_type": entry.get("gate_type"),
            }
        )
        outcome = evaluate_gate_ratchet_canaries(
            candidate_gate,
            entry,
            golden_trajectories=golden_trajs,
            base_dir=base_dir,
            min_pass_fixtures=min_pass,
            min_fail_fixtures=min_fail,
        )
        if outcome["promotion_decision"] != "promote":
            print(f"HIT gate_ratchet_canaries ({cid}): {outcome['hold_reasons']}")
            hits_found = True
        else:
            print(f"PASS gate_ratchet_canaries ({cid})")
    return hits_found


def _run_gate_ratchet_gate(
    gate: Mapping[str, Any],
    base_dir: Path,
    _failures_path: Path,
) -> bool:
    """Run sample verification for gate_ratchet_check."""
    clean_promote = build_gate_ratchet_record(
        gap_description="Model chose output format when recipient metadata was absent.",
        decision="promote_to_gate",
        rationale="Deterministic recipient check enforces catalog alignment at zero token cost.",
        target_gate="output_format_selection_check",
        scope_files=["src/mprovenAI/harness/run_gates.py", "tests/test_skill_and_gate_seed.py"],
    )
    clean_model_only = build_gate_ratchet_record(
        gap_description="Model synthesized novel wording for an open architectural question.",
        decision="keep_model_only",
        rationale="Free-form synthesis remains open-ended until a repeatable rule emerges.",
    )
    dirty_cases: list[tuple[str, dict[str, Any]]] = [
        (
            "missing gap description",
            {"decision": "keep_model_only", "rationale": "Requires open-ended judgment."},
        ),
        (
            "invalid decision",
            {
                "gap_description": "Ambiguous step transition.",
                "decision": "auto_skip",
                "rationale": "Invalid decision enum.",
            },
        ),
        (
            "promote missing target gate",
            {
                "gap_description": "Repeated formatting drift.",
                "decision": "promote_to_gate",
                "rationale": "Deterministic check is viable.",
                "scope_files": ["src/mprovenAI/harness/run_gates.py"],
            },
        ),
        (
            "promote missing scope files",
            {
                "gap_description": "Repeated formatting drift.",
                "decision": "promote_to_gate",
                "rationale": "Deterministic check is viable.",
                "target_gate": "format_gate",
            },
        ),
        (
            "negative framing rationale",
            {
                "gap_description": "Repeated formatting drift.",
                "decision": "keep_model_only",
                "rationale": "Do not promote this yet.",
            },
        ),
    ]
    hits_found = False
    for label, clean, expect_promote in (
        ("promote", clean_promote, True),
        ("keep model only", clean_model_only, False),
    ):
        outcome = evaluate_gate_ratchet(clean)
        if (
            gate_ratchet_review_check(clean)
            or outcome["status"] != "accepted"
            or outcome["promote"] is not expect_promote
        ):
            print(f"HIT gate_ratchet_review_check: clean {label} flagged ({outcome})")
            hits_found = True
        else:
            print(f"PASS gate_ratchet_review_check (clean {label})")
    for label, dirty in dirty_cases:
        outcome = evaluate_gate_ratchet(dirty)
        if not gate_ratchet_review_check(dirty) or outcome["status"] != "blocked":
            print(f"HIT gate_ratchet_review_check: dirty {label} unflagged ({outcome})")
            hits_found = True
        else:
            print(f"PASS gate_ratchet_review_check (rejects {label})")
    if _run_ratchet_canary_catalog_checks(gate, base_dir):
        hits_found = True
    return hits_found
