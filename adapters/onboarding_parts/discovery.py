"""Catalog-driven local runtime discovery, live usage snapshots, and ``--doctor`` diagnostics."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib import parse as urllib_parse

from adapters.contracts import EnvSecretResolver, SecretResolver, parse_secret_ref
from adapters.transport import HttpProbeCallable, is_valid_http_endpoint
from mprovenAI.harness.runtime_policy import redact_payload_values

from .namespace import live_onboarding
from .ollama import _partition_slots_by_runtime
from .slots import _normalize_model_entries

DEFAULT_LOCAL_PROBE_TIMEOUT_SECONDS = 3
DEFAULT_PERIOD_BUDGET_USD = 25.0
VALID_SNAPSHOT_SCOPES = frozenset({"user", "workspace", "organization"})
EnvGetter = Callable[[str], str | None]


def _normalize_host_endpoint(raw: str | None) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = urllib_parse.urlsplit(raw.strip() if "://" in raw else f"http://{raw.strip()}")
    if p.scheme.lower() not in {"http", "https"} or not p.hostname:
        return None
    host = "127.0.0.1" if p.hostname in {"0.0.0.0", "::"} else p.hostname
    netloc = f"{host}:{p.port}" if p.port is not None else host
    return urllib_parse.urlunsplit((p.scheme.lower(), netloc, p.path.rstrip("/"), "", ""))


def _candidate_local_endpoints(atype: str, configured: str, ollama_host: str | None) -> list[str]:
    cfg, out = _normalize_host_endpoint(configured), []
    for base in (x for x in (ollama_host if atype == "ollama" else None, cfg) if x):
        out.append(base)
        p = urllib_parse.urlsplit(base)
        if (p.hostname or "").lower() == "localhost":
            netloc = f"127.0.0.1:{p.port}" if p.port is not None else "127.0.0.1"
            out.append(urllib_parse.urlunsplit((p.scheme, netloc, p.path.rstrip("/"), "", "")))
    return list(dict.fromkeys(out))


def _probe_group(
    adapter: Any, key: tuple[str, str], slots: Sequence[Mapping[str, Any]], opts: tuple[Any, ...]
) -> dict[str, Any]:
    atype, cands = key[0], _candidate_local_endpoints(key[0], key[1], opts[0])
    probe, chosen, ok, tags = {}, (cands[0] if cands else None), False, []
    pkw = {"timeout_seconds": max(1, int(opts[1])), "probe_transport": opts[2]}
    for cand in cands:
        probe = adapter.probe_endpoint_reachability(slots[0], endpoint_url_override=cand, **pkw)
        chosen = cand
        if probe.get("reachable"):
            ok, tags = True, list(dict.fromkeys(map(str, probe.get("discovered_models", []))))
            break
    return {
        "adapter_type": atype,
        "slot_ids": [str(s["model_id"]) for s in slots],
        "endpoint_url": chosen,
        "candidate_endpoints": cands,
        "reachable": ok,
        "installed_models": tags,
        "error": None if ok else (probe.get("error") or "local endpoint_url absent"),
        "next_steps": [f"Local {atype} ready." if ok else f"Start {atype} or use cloud."],
    }


def discover_local_runtime_models(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    probe_transport: HttpProbeCallable | None = None,
    env_getter: EnvGetter | None = None,
    timeout_seconds: int = DEFAULT_LOCAL_PROBE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Discover reachable cataloged local runtimes and installed tags from ``/v1/models``."""
    ollama_slots, alt_local, _ = _partition_slots_by_runtime(
        models_catalog, live_onboarding("load_onboarding_profiles_map")(onboarding_profiles)
    )
    ov = endpoint_url_overrides or {}
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for s in (*ollama_slots, *alt_local):
        ep = str(ov.get(str(s.get("model_id", "")).strip()) or s.get("endpoint_url") or "").strip()
        grouped.setdefault((str(s.get("adapter_type", "")).strip() or "local", ep), []).append(s)
    ollama_host = _normalize_host_endpoint((env_getter or os.environ.get)("OLLAMA_HOST"))
    adapter = live_onboarding("GenericCatalogModelAdapter").for_catalog_models(
        models_catalog, http_probe=probe_transport
    )
    opts = (ollama_host, timeout_seconds, probe_transport)
    runtimes = [_probe_group(adapter, k, sl, opts) for k, sl in grouped.items()]
    r_ids = [sid for rt in runtimes if rt["reachable"] for sid in rt["slot_ids"]]
    tags = [t for rt in runtimes if rt["reachable"] for t in rt["installed_models"]]
    return {
        "any_reachable": bool(r_ids),
        "reachable_slot_ids": r_ids,
        "discovered_models": list(dict.fromkeys(tags)),
        "ollama_host_env": ollama_host,
        "runtimes": runtimes,
        "next_steps": [f"Local ready: {', '.join(r_ids)}." if r_ids else "Offline."],
    }


def _resolve_default_backend(
    options: Sequence[Mapping[str, Any]], preferred: str | None
) -> str | None:
    active_ids = [str(o["adapter_id"]) for o in options if str(o["status"]) == "active"]
    pref = preferred.strip() if isinstance(preferred, str) else ""
    if pref:
        if active_ids and pref not in active_ids:
            raise ValueError(f"preferred_secret_backend {pref!r} outside active: {active_ids}")
        return pref
    for o in options:
        if str(o["status"]) == "active" and o.get("environment_allowed", True):
            return str(o["adapter_id"])
    return active_ids[0] if active_ids else None


def _diagnose_secret_backends(
    secrets_cat: Mapping[str, Any] | None,
    resolver: SecretResolver,
    profiles: Any,
    opts: tuple[str, str | None],
) -> tuple[list[dict[str, Any]], dict[str, bool], str | None]:
    env, preferred = opts
    options = live_onboarding("list_secret_backend_options")(
        secrets_cat, environment=env, secret_resolver=resolver, onboarding_profiles=profiles
    )
    default_id = _resolve_default_backend(options, preferred)
    get_res, diags = getattr(resolver, "get_resolver", None), []
    for opt in options:
        aid = str(opt["adapter_id"])
        res = (
            get_res(aid)
            if callable(get_res)
            else (resolver if resolver.adapter_id == aid else None)
        )
        avail, ready, guidance = False, False, str(opt["recommended_use_case"])
        if res is not None and bool(opt.get("environment_allowed", True)):
            chk = getattr(res, "check_backend_readiness", None)
            if callable(chk):
                info = dict(chk())
                avail = bool(info.get("available", False))
                ready = avail and bool(info.get("unlocked", True))
                guidance = str(info.get("guidance") or guidance)
            else:
                avail, ready, guidance = True, True, f"Backend {aid!r} ready."
        diags.append(
            {
                "adapter_id": aid,
                "status": str(opt["status"]),
                "preference_rank": int(opt["preference_rank"]),
                "recommended_default": default_id is not None and aid == default_id,
                "available": avail,
                "ready": ready,
                "guidance": guidance,
            }
        )
    diags.sort(key=lambda d: (not d["recommended_default"], d["preference_rank"], d["adapter_id"]))
    return diags, {str(d["adapter_id"]): bool(d["ready"]) for d in diags}, default_id


def _probe_cloud_secret(
    declared_ref: str, explicit: bool, ctx: Mapping[str, Any]
) -> tuple[bool, str | None]:
    try:
        parsed = parse_secret_ref(declared_ref)
    except ValueError:
        return False, None
    cands: list[tuple[str, str]] = []
    pref = ctx.get("preferred_secret_backend")
    if not explicit and isinstance(pref, str) and pref.strip():
        cands.append((pref.strip(), f"secret://{pref.strip()}/{parsed.scope}/{parsed.key_name}"))
    cands.append((parsed.adapter_id, parsed.raw_ref))
    if not explicit:
        cands.extend(
            (str(b["adapter_id"]), f"secret://{b['adapter_id']}/{parsed.scope}/{parsed.key_name}")
            for b in ctx["secret_backends"]
            if b.get("status") == "active" and b.get("ready")
        )
    validate = live_onboarding("validate_secret_ref_setup")
    vkw = {
        "secrets_catalog": ctx.get("secrets_catalog"),
        "onboarding_profiles": ctx.get("onboarding_profiles"),
        "secret_resolver": ctx["resolver"],
        "environment": ctx["env"],
        "probe_resolve": True,
    }
    for bid, ref in dict.fromkeys(cands):
        if bid not in ctx["ready_map"] or ctx["ready_map"][bid]:
            res = validate(ref, **vkw)
            if res.ready and res.resolved:
                return True, bid
    return False, None


def _evaluate_slot(
    entry: Mapping[str, Any], is_local: bool, ctx: Mapping[str, Any]
) -> dict[str, Any]:
    mid = str(entry["model_id"])
    raw_ep = (ctx.get("endpoint_url_overrides") or {}).get(mid) or entry.get("endpoint_url")
    ep = str(raw_ep).strip() if isinstance(raw_ep, str) else ""
    ok, backend = False, None
    if is_local:
        ok, reason = mid in ctx["reachable_local"], "local reachable"
        if not ok:
            reason = "local offline"
    else:
        explicit = (ctx.get("secret_ref_overrides") or {}).get(mid)
        sref = str(explicit or entry.get("secret_ref") or "").strip() or None
        reason = "endpoint unconfigured"
        if is_valid_http_endpoint(ep):
            ok, backend = (
                (True, None) if sref is None else _probe_cloud_secret(sref, bool(explicit), ctx)
            )
            reason = "ready" if ok else "secret unset"
    return {
        "model_id": mid,
        "runtime_kind": "local" if is_local else "cloud",
        "health_status": "healthy" if ok else "unavailable",
        "secret_resolved": ok and not is_local and backend is not None,
        "resolved_secret_backend": backend,
        "reason": reason,
    }


def _assemble_snapshot(
    entries: Sequence[Mapping[str, Any]], diags: Sequence[Mapping[str, Any]], scope: str, now: Any
) -> dict[str, Any]:
    def _pos(v: Any) -> int | None:
        return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None

    period, readings = DEFAULT_PERIOD_BUDGET_USD, []
    for e, d in zip(entries, diags, strict=True):
        raw_qp = e.get("quota_policy")
        qp: Mapping[str, Any] = raw_qp if isinstance(raw_qp, Mapping) else {}
        if isinstance(qp.get("monthly_budget_usd"), int | float):
            period = max(period, float(qp["monthly_budget_usd"]))
        readings.append(
            {
                "model_id": str(d["model_id"]),
                "remaining_rpm": _pos(e.get("rpm_limit")),
                "remaining_tpm": _pos(e.get("tpm_limit")),
                "remaining_daily_tokens": _pos(qp.get("daily_token_limit")),
                "cooldown_until_utc": None,
                "health_status": str(d["health_status"]),
            }
        )
    ts = now.strip() if isinstance(now, str) and now.strip() else ""
    budget = round(period, 6)
    return {
        "snapshot_at_utc": ts or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scope": scope.strip() if scope.strip() in VALID_SNAPSHOT_SCOPES else "workspace",
        "remaining_budget_usd": budget,
        "period_budget_usd": budget,
        "quota_headroom_ratio": 1.0,
        "models": readings,
        "schema_maturity": "provisional",
    }


def _build_readiness_bundle(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any], opts: Mapping[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]], str | None, list[dict[str, Any]], dict[str, Any]]:
    secrets_cat, profiles = opts.get("secrets_catalog"), opts.get("onboarding_profiles")
    env, local_disc = str(opts.get("environment") or "local"), opts.get("local_discovery")
    if isinstance(local_disc, Mapping):
        disc = dict(local_disc)
    else:
        keys = ("onboarding_profiles", "endpoint_url_overrides", "probe_transport", "env_getter")
        dkw: dict[str, Any] = {k: opts.get(k) for k in keys}
        t_sec = int(opts.get("timeout_seconds", DEFAULT_LOCAL_PROBE_TIMEOUT_SECONDS))
        disc = discover_local_runtime_models(models_catalog, timeout_seconds=t_sec, **dkw)
    reg = live_onboarding("build_default_secret_resolver_registry")
    env_res = EnvSecretResolver(env_getter=opts.get("env_getter"))
    res = opts.get("secret_resolver") or reg(secrets_catalog=secrets_cat, env_resolver=env_res)
    backends, ready_map, default_b = _diagnose_secret_backends(
        secrets_cat, res, profiles, (env, opts.get("preferred_secret_backend"))
    )
    parts = _partition_slots_by_runtime(
        models_catalog, live_onboarding("load_onboarding_profiles_map")(profiles)
    )
    ctx = {
        **opts,
        "secret_backends": backends,
        "ready_map": ready_map,
        "resolver": res,
        "env": env,
        "reachable_local": set(map(str, disc.get("reachable_slot_ids", []))),
    }
    local_ids = {str(s["model_id"]) for s in (*parts[0], *parts[1])}
    entries = _normalize_model_entries(models_catalog)
    diags = [_evaluate_slot(e, str(e["model_id"]) in local_ids, ctx) for e in entries]
    scope = str(opts.get("scope") or "workspace")
    snap = _assemble_snapshot(entries, diags, scope, opts.get("now_utc"))
    return disc, backends, default_b, diags, snap


def _doctor_status(
    rl: Sequence[str], rc: Sequence[str], backends: Sequence[Mapping[str, Any]], default_b: Any
) -> tuple[str, str]:
    active_ids = [str(b["adapter_id"]) for b in backends if b.get("status") == "active"]
    b_def = str(default_b) if default_b else (active_ids[0] if active_ids else "catalog backend")
    if rl and rc:
        return "ready_local_and_cloud", f"Local and cloud ready: {', '.join([*rl, *rc])}."
    if rl:
        return "ready_local_only", f"Local ready: {', '.join(rl)}; cloud via {b_def}."
    if rc:
        return "ready_cloud_only", f"Cloud-first ready via {', '.join(rc)}."
    b_list = ", ".join(active_ids) or b_def
    return "needs_setup", f"Add key in {b_list} (default: {b_def}), or start local."


def build_live_usage_snapshot(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any], **kwargs: Any
) -> dict[str, Any]:
    """Translate local reachability and secret readiness into a Draft 2020-12 ``usage_snapshot``."""
    return _build_readiness_bundle(models_catalog, kwargs)[4]


def run_runtime_doctor(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any], **kwargs: Any
) -> dict[str, Any]:
    """Combine local discovery, redacted secret diagnostics, and live ``usage_snapshot``."""
    disc, backends, default_b, diags, snap = _build_readiness_bundle(models_catalog, kwargs)
    healthy = [d for d in diags if d["health_status"] == "healthy"]
    rl = [str(d["model_id"]) for d in healthy if d["runtime_kind"] == "local"]
    rc = [str(d["model_id"]) for d in healthy if d["runtime_kind"] != "local"]
    status, step = _doctor_status(rl, rc, backends, default_b)
    report = {
        "status": status,
        "ready": bool(healthy),
        "ready_slots": [*rl, *rc],
        "ready_local_slots": rl,
        "ready_cloud_slots": rc,
        "local_runtimes": disc["runtimes"],
        "discovered_local_models": disc["discovered_models"],
        "default_secret_backend": default_b,
        "secret_backends": backends,
        "slot_diagnostics": diags,
        "usage_snapshot": snap,
        "next_steps": [step],
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))
