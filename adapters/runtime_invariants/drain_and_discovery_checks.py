"""Behavioral runtime invariant (3) distinct-family diversity and local fallback."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.contracts import EnvSecretResolver, SecretResolverRegistry
from adapters.model_check_parts.gate_loop import run_drafter_checker_gate_loop
from adapters.quota_engine.drain.modes import build_default_drain_job_runner
from adapters.quota_engine.drain.planner import run_drain_session
from adapters.runtime_invariants.fixtures import (
    APPROVED_VERDICT_JSON,
    make_memory_engine,
    make_models_probe_response,
    make_ok_chat_response,
    synth_cloud_slot,
    synth_eval_runtime_catalogs,
    synth_local_slot,
    synth_secrets_catalog,
)
from adapters.secret_parts.bitwarden import BitwardenCommandResult, BitwardenSecretResolver
from adapters.transport import HttpTransportResponse


def _chat_or_verdict_http(
    seen_models: list[str], *, prompt_tokens: int = 16, comp_tokens: int = 12
) -> Any:
    def _http(_u: str, _h: Mapping[str, str], body: bytes, _t: int) -> HttpTransportResponse:
        req = json.loads(body.decode("utf-8"))
        seen_models.append(str(req.get("model") or ""))
        msgs = json.dumps(req.get("messages") or [])
        txt = (
            APPROVED_VERDICT_JSON
            if ("AuditVerdict" in msgs or "plain_english_summary" in msgs)
            else '{"status":"ready","summary":"ok","next_action":"proceed"}'
        )
        return make_ok_chat_response(txt, prompt_tokens=prompt_tokens, comp_tokens=comp_tokens)

    return _http


def _validate_local_fallback_summary(
    summary: Mapping[str, Any], seen_models: list[str], trace: Path
) -> list[str]:
    errors: list[str] = []
    if summary.get("status") != "completed":
        errors.append(
            f"local fallback drain status expected completed, got {summary.get('status')!r}"
        )
    if int((summary.get("metrics") or {}).get("jobs_completed") or 0) < 1:
        errors.append(f"local fallback drain completed 0 jobs: {summary.get('metrics')!r}")
    if not {"synth-alpha:8b", "synth-gamma:14b"}.issubset(set(seen_models)):
        errors.append(f"expected both distinct local models in seen_models, got {seen_models!r}")
    if "synth-org/synth-beta-70b" in seen_models:
        errors.append("locked cloud model was invoked despite pre-flight exclusion")
    skipped = (summary.get("budget_plan") or {}).get("skipped_unauthenticated_slots") or ()
    if not any(
        isinstance(s, Mapping) and s.get("slot_id") == "synth_cloud_locked" for s in skipped
    ):
        errors.append(f"synth_cloud_locked absent from skipped_unauthenticated_slots: {skipped!r}")
    if not trace.is_file():
        errors.append(f"expected trace log file to be written at {trace}")
    elif "distinct_model_family_violation" in trace.read_text("utf-8"):
        errors.append("distinct_model_family_violation recorded for distinct local fallback")
    return errors


def check_distinct_family_diversity_and_local_fallback() -> list[str]:
    """Verify Invariant 3: locked cloud falls back to distinct local pair; same-family blocks."""
    errors: list[str] = []
    now = datetime(2026, 12, 31, 22, 0, 0, tzinfo=UTC)
    engine, store = make_memory_engine(now)
    models = {
        "models": [
            synth_cloud_slot(
                "synth_cloud_locked",
                provider="synth_cloud_a",
                upstream_model="synth-org/synth-beta-70b",
                secret_ref="secret://bitwarden/workspace/synth_locked",
            ),
            synth_local_slot("synth_local_a", "synth-alpha:8b"),
            synth_local_slot("synth_local_b", "synth-gamma:14b"),
        ]
    }
    secrets_cat = synth_secrets_catalog()
    dummy_env = {"BW_SESSION": "dummy-locked-token"}.get
    locked_bw = BitwardenSecretResolver(
        command_runner=lambda _a: BitwardenCommandResult(0, json.dumps({"status": "locked"}), ""),
        session_getter=dummy_env,
    )
    reg = SecretResolverRegistry([locked_bw, EnvSecretResolver(env_getter=lambda _k: None)])
    seen_models: list[str] = []
    http_fn = _chat_or_verdict_http(seen_models)

    def fake_probe(url: str, _h: Mapping[str, str], _t: int) -> HttpTransportResponse:
        if "localhost" in url or "127.0.0.1" in url:
            return make_models_probe_response(("synth-alpha:8b", "synth-gamma:14b"))
        return HttpTransportResponse(503, '{"error":"offline"}', {}, 2)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "traces.jsonl"
            runner = build_default_drain_job_runner(
                mode="calibrate",
                models_catalog=models,
                trajectory_log_path=trace,
                http_transport=http_fn,
                probe_transport=fake_probe,
                secret_resolver=reg,
                secrets_catalog=secrets_cat,
                env_getter=dummy_env,
                **synth_eval_runtime_catalogs(),
            )
            summary = run_drain_session(
                engine,
                models,
                mode="calibrate",
                for_duration="2h",
                now=now,
                reports_dir=Path(tmp),
                job_runner=runner,
                sleeper=lambda _s: None,
                max_iterations=1,
                secret_resolver=reg,
                secrets_catalog=secrets_cat,
                env_getter=dummy_env,
                warm_local_models=(),
                warehouse_projector=lambda: {"rows_ingested": 1},
            )
            errors.extend(_validate_local_fallback_summary(summary, seen_models, trace))
    finally:
        store.close()

    same_seen: list[str] = []
    same_models = {
        "models": [
            synth_local_slot("synth_local_a", "synth-alpha:8b"),
            synth_local_slot("synth_local_a2", "synth-alpha:14b"),
        ]
    }
    same_rep = run_drafter_checker_gate_loop(
        "Return compact status JSON.",
        "Same-family guard check.",
        drafter_slot_id="synth_local_a",
        checker_slot_id="synth_local_a2",
        models_catalog=same_models,
        expect_audit_verdict=True,
        http_transport=_chat_or_verdict_http(same_seen),
    )
    fids = (same_rep.get("gates") or {}).get("failure_ids") or []
    if (
        same_rep.get("agreement_status") != "blocked"
        or "distinct_model_family_violation" not in fids
    ):
        errors.append(f"same-family local pair was not blocked cleanly: {same_rep.get('gates')!r}")
    if "synth-alpha:14b" in same_seen:
        errors.append("same-family checker was invoked despite distinct_model_family_gate")
    return errors


__all__ = ["_chat_or_verdict_http", "check_distinct_family_diversity_and_local_fallback"]
