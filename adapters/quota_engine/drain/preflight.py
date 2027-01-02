"""Pre-flight credential readiness gate and checker-fault helpers for offline drain."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, assert_never

from adapters.contracts import (
    DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
    EnvSecretResolver,
    SecretResolver,
)
from adapters.model_check_parts.model_lineage import canonical_provider_key
from adapters.quota_engine.classifier_rules import neurons_to_max_tokens
from adapters.quota_engine.drain.outcomes import (
    DrainOutcome,
    did_run_invoke_provider,
    parse_drain_outcome,
)
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_SECRETS_CATALOG_PATH = Path("catalogs/secrets.json")


def _load_optional_catalog(path: Path) -> Mapping[str, Any] | None:
    loaded, err = load_catalog_payload(path)
    return loaded if err is None and isinstance(loaded, Mapping) else None


PREFLIGHT_OPT_KEYS: tuple[str, ...] = (
    "secret_resolver",
    "secrets_catalog",
    "onboarding_profiles",
    "preferred_secret_backend",
    "env_getter",
    "environment",
)


def _slot_provider(slot: Mapping[str, Any]) -> str:
    return canonical_provider_key(
        str(slot.get("provider") or ""),
        slot_id=str(slot.get("model_id") or ""),
        endpoint_url=str(slot.get("endpoint_url") or "").strip() or None,
    )


def _slot_requires_credentials(slot: Mapping[str, Any]) -> tuple[str | None, bool]:
    from adapters.transport_parts.endpoint_vars import (  # noqa: PLC0415
        extract_endpoint_var_names,
        normalize_endpoint_secret_vars,
    )

    sref = str(slot.get("secret_ref") or "").strip() or None
    ep = str(slot.get("endpoint_url") or "").strip()
    has_vars = bool(
        extract_endpoint_var_names(ep)
        or normalize_endpoint_secret_vars(slot.get("endpoint_secret_vars"))
    )
    return sref, bool(sref or has_vars)


def _unauth_reason(
    sref: str | None,
    backends: Sequence[Mapping[str, Any]],
    ready_map: Mapping[str, bool],
    preferred_secret_backend: str | None = None,
) -> str:
    backend_id = str(preferred_secret_backend or "").strip()
    if not backend_id and sref and sref.startswith("secret://"):
        backend_id = sref.removeprefix("secret://").split("/", 1)[0].strip()
    if backend_id and backend_id in ready_map and not ready_map[backend_id]:
        if any(str(d.get("adapter_id") or "") == backend_id for d in backends):
            return f"vault unauthenticated / {backend_id} not ready"
        return f"vault unauthenticated ({backend_id})"
    return (
        "vault unauthenticated / no secret backend ready"
        if (ready_map and not any(ready_map.values()))
        else "credentials unset"
    )


def _probe_single_cloud_slot(
    slot: Mapping[str, Any],
    probe_ctx: Mapping[str, Any],
    *,
    probe_cloud_fn: Any,
    probe_vars_fn: Any,
) -> tuple[bool, str | None, dict[str, Any] | None]:
    sid, prov = str(slot.get("model_id") or "").strip(), _slot_provider(slot)
    sref, requires_creds = _slot_requires_credentials(slot)
    if prov == "local_gpu" or not requires_creds:
        return True, None, None
    ep = str(slot.get("endpoint_url") or "").strip()
    ok, backend = (True, None) if sref is None else probe_cloud_fn(sref, False, probe_ctx)
    if ok:
        ok, var_b = probe_vars_fn(ep, slot, probe_cloud_fn, probe_ctx)
        backend = backend or var_b
    if ok:
        return True, backend, None
    reason = _unauth_reason(
        sref,
        probe_ctx["secret_backends"],
        probe_ctx["ready_map"],
        preferred_secret_backend=probe_ctx.get("preferred_secret_backend"),
    )
    row = {
        "slot_id": sid,
        "provider": prov,
        "upstream_model": str(slot.get("upstream_model") or "").strip(),
        "secret_ref": sref,
        "reason": reason,
    }
    return False, None, row


def preflight_drain_cloud_credentials(  # noqa: PLR0913
    eligible_models: Sequence[Mapping[str, Any]],
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    secret_resolver: SecretResolver | None = None,
    preferred_secret_backend: str | None = None,
    env_getter: Callable[[str], str | None] | None = None,
    environment: str = "local",
    secrets_catalog_path: Path = DEFAULT_SECRETS_CATALOG_PATH,
    onboarding_profiles_path: Path = DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
) -> tuple[list[Mapping[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Probe real cloud credentials on the main thread ahead of wave planning.

    Returns ``(ready_models, skipped_unauthenticated_slots, resolved_secret_backends)``.
    Local slots and credential-free synthetic slots pass through directly.
    """
    needs_probe = any(
        _slot_provider(m) != "local_gpu" and _slot_requires_credentials(m)[1]
        for m in eligible_models
    )
    if not needs_probe:
        return list(eligible_models), [], {}

    from adapters.onboarding_parts.discovery import (  # noqa: PLC0415
        _diagnose_secret_backends,
        _probe_cloud_secret,
    )
    from adapters.onboarding_parts.namespace import live_onboarding  # noqa: PLC0415
    from adapters.transport_parts.endpoint_vars import probe_endpoint_secret_vars  # noqa: PLC0415

    sec_cat = (
        secrets_catalog
        if secrets_catalog is not None
        else _load_optional_catalog(secrets_catalog_path)
    )
    profiles = (
        onboarding_profiles
        if onboarding_profiles is not None
        else _load_optional_catalog(onboarding_profiles_path)
    )
    resolver = secret_resolver or live_onboarding("build_default_secret_resolver_registry")(
        secrets_catalog=sec_cat, env_resolver=EnvSecretResolver(env_getter=env_getter)
    )
    backends, ready_map, _default_b = _diagnose_secret_backends(
        sec_cat, resolver, profiles, (environment, preferred_secret_backend)
    )
    probe_ctx: dict[str, Any] = {
        "secrets_catalog": sec_cat,
        "onboarding_profiles": profiles,
        "secret_backends": backends,
        "ready_map": ready_map,
        "resolver": resolver,
        "env": environment,
        "preferred_secret_backend": preferred_secret_backend,
    }
    ready: list[Mapping[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    resolved_backends: dict[str, str] = {}
    for slot in eligible_models:
        ok, backend, skip_row = _probe_single_cloud_slot(
            slot,
            probe_ctx,
            probe_cloud_fn=_probe_cloud_secret,
            probe_vars_fn=probe_endpoint_secret_vars,
        )
        if ok:
            ready.append(slot)
            if backend and (sid := str(slot.get("model_id") or "").strip()):
                resolved_backends[sid] = backend
        elif skip_row is not None:
            skipped.append(skip_row)
    return ready, skipped, resolved_backends


def is_checker_only_drain_result(res: Mapping[str, Any] | None) -> bool:
    """Return True when a drain job result reflects a checker-only or pairing fault."""
    if not isinstance(res, Mapping):
        return False
    if bool(res.get("checker_only_fault")):
        return True
    role = str(res.get("fault_role") or res.get("fault_owner") or "").strip().lower()
    return role == "checker"


def is_checker_fault_run(run: Mapping[str, Any]) -> bool:
    """Return True when one eval sweep run metric attributes its fault to the checker."""
    return (
        bool(run.get("checker_infra"))
        or str(run.get("fault_owner") or "").strip().lower() == "checker"
        or str(run.get("fault_role") or "").strip().lower() == "checker"
    )


def _checker_failure_ids_from_runs(runs: Sequence[Mapping[str, Any]]) -> list[str]:
    out: list[str] = []
    for run in runs:
        if not is_checker_fault_run(run):
            continue
        raw = run.get("checker_failure_ids") or [run.get("failure_reason") or ""]
        for fid in raw:
            if (clean := str(fid).strip()) and clean not in out:
                out.append(clean)
    return out or ["checker_unavailable"]


def _run_total_tokens(run: Mapping[str, Any]) -> int:
    return int(run.get("total_tokens") or 0) or (
        int(run.get("input_tokens") or 0) + int(run.get("output_tokens") or 0)
    )


def summarize_calibrate_runs(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize eval_sweep runs for a drain calibration item with checker-fault isolation."""
    ok = any(r.get("status") == "ok" for r in runs)
    checker_only = bool(runs) and not ok and all(is_checker_fault_run(r) for r in runs)
    drafter_ok = ok or (checker_only and any(int(r.get("output_tokens") or 0) > 0 for r in runs))
    payload: dict[str, Any] = {
        "succeeded": ok,
        "drafter_succeeded": drafter_ok,
        "status_code": 200 if (ok or checker_only) else 503,
        "total_tokens": sum(_run_total_tokens(r) for r in runs),
        "cost_usd": sum(float(r.get("estimated_cost_usd") or 0.0) for r in runs),
        "task_kind": "calibrate",
        "trials_recorded": sum(1 for r in runs if did_run_invoke_provider(r)),
        "already_recorded": True,
    }
    if checker_only:
        payload.update(
            {
                "checker_only_fault": True,
                "fault_role": "checker",
                "checker_failure_ids": _checker_failure_ids_from_runs(runs),
            }
        )
    return payload


def append_plan_skipped_unauth_lines(lines: list[str], plan: Mapping[str, Any]) -> None:
    """Append pre-flight unauthenticated cloud slots to CLI drain plan output."""
    skipped = [
        i for i in (plan.get("skipped_unauthenticated_slots") or ()) if isinstance(i, Mapping)
    ]
    if not skipped:
        return
    lines.append("Skipped (Credentials Unset / Vault Unauthenticated):")
    lines.extend(
        f"  - {i.get('slot_id')} ({i.get('provider')} | {i.get('upstream_model')}): "
        f"{i.get('reason') or 'credentials unset'}"
        for i in skipped
    )


def did_drain_result_consume_call(out: DrainOutcome | str, res: Mapping[str, Any]) -> bool:
    """Return True when a drain job outcome executed a real provider call."""
    outcome = parse_drain_outcome(out)
    match outcome:
        case DrainOutcome.DONE:
            return True
        case DrainOutcome.FAILED | DrainOutcome.HALTED:
            return max(0, int(res.get("trials_recorded") or 0)) > 0
        case DrainOutcome.CHECKER_SKIPPED:
            return max(0, int(res.get("trials_recorded") or 0)) > 0 and bool(
                res.get("drafter_succeeded")
            )
        case DrainOutcome.SKIP | DrainOutcome.POST_RESET_SKIP:
            return False
        case _ as unreachable:
            assert_never(unreachable)


def _funnel_outcome_flags(
    runs: Sequence[Mapping[str, Any]], stage: str
) -> tuple[bool, bool, bool, bool]:
    checker_only = bool(runs)
    has_clean_ok = has_infra = has_qfail = has_out = False
    for run in runs:
        has_out = has_out or int(run.get("output_tokens") or 0) > 0
        if is_checker_fault_run(run):
            continue
        checker_only = False
        if run.get("status") == "ok" and not run.get("infra_fault"):
            has_clean_ok = True
            has_qfail = has_qfail or run.get("benchmark_passed") is False
        else:
            has_infra = True
    ok = has_clean_ok and not (stage == "screen" and has_infra and not has_qfail)
    bench_ok = bool(runs) and not has_infra and not has_qfail and not checker_only
    return ok, bench_ok, checker_only, (ok or (checker_only and has_out))


def summarize_funnel_runs(runs: Sequence[Mapping[str, Any]], stage: str) -> dict[str, Any]:
    """Summarize screening or real-work sweep runs into a drain job result."""
    ok, bench_ok, checker_only, drafter_ok = _funnel_outcome_flags(runs, stage)
    payload: dict[str, Any] = {
        "succeeded": ok,
        "drafter_succeeded": drafter_ok,
        "screen_passed": bench_ok,
        "benchmark_passed": bench_ok,
        "status_code": 200 if (ok or checker_only) else 503,
        "total_tokens": sum(_run_total_tokens(r) for r in runs),
        "cost_usd": sum(float(r.get("estimated_cost_usd") or 0.0) for r in runs),
        "task_kind": "calibrate",
        "funnel_stage": stage,
        "trials_recorded": sum(1 for r in runs if did_run_invoke_provider(r)),
        "already_recorded": True,
    }
    if checker_only:
        payload.update({"checker_only_fault": True, "fault_role": "checker"})
    return payload


def append_brief_checker_skipped_line(lines: list[str], metrics: Mapping[str, Any]) -> None:
    """Append checker-skipped models bullet to Morning Brief when non-empty."""
    skipped = [
        str(m).strip() for m in (metrics.get("checker_skipped_models") or ()) if str(m).strip()
    ]
    if skipped:
        lines.append(f"- **Checker-Skipped Models**: `{', '.join(skipped)}`")


def append_brief_skipped_unauth_section(lines: list[str], plan: Mapping[str, Any]) -> None:
    """Append pre-flight unauthenticated cloud slots to Morning Brief Markdown."""
    skipped = [
        i for i in (plan.get("skipped_unauthenticated_slots") or ()) if isinstance(i, Mapping)
    ]
    if not skipped:
        return
    lines.extend(["", "## Skipped (Credentials Unset / Vault Unauthenticated)", ""])
    lines.extend(
        f"- `{i.get('slot_id')}` (`{i.get('provider')}` | `{i.get('upstream_model')}`): "
        f"{i.get('reason') or 'credentials unset'}"
        for i in skipped
    )


def build_sweep_control_opts(item: Mapping[str, Any]) -> dict[str, Any]:
    """Build intra-sweep ``budget_config`` and cutoff kwargs aligned to ``window_metric``."""
    extra: dict[str, Any] = {}
    rem = item.get("remaining_session_budget")
    if isinstance(rem, int) and not isinstance(rem, bool) and rem > 0:
        metric = str(item.get("window_metric") or "requests").strip().lower()
        if metric == "tokens":
            extra["budget_config"] = {"max_total_tokens": rem}
        elif metric == "neurons":
            extra["budget_config"] = {"max_total_tokens": neurons_to_max_tokens(rem)}
        else:
            extra["budget_config"] = {"max_iterations": rem}
    stop_ev = item.get("stop_event")
    if isinstance(stop_ev, threading.Event):
        extra["stop_event"] = stop_ev
    if (deadline := item.get("deadline_utc")) is not None:
        extra["deadline_utc"] = deadline
        if callable(clk := item.get("deadline_clock")):
            extra["deadline_clock"] = clk
    return extra


__all__ = [
    "PREFLIGHT_OPT_KEYS",
    "append_brief_checker_skipped_line",
    "append_brief_skipped_unauth_section",
    "append_plan_skipped_unauth_lines",
    "build_sweep_control_opts",
    "did_drain_result_consume_call",
    "is_checker_fault_run",
    "is_checker_only_drain_result",
    "preflight_drain_cloud_credentials",
    "summarize_calibrate_runs",
    "summarize_funnel_runs",
]
