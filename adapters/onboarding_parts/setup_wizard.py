"""Interactive catalog-driven guided setup wizard for local runtimes and secret backends."""

from __future__ import annotations

import getpass
import importlib
import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.contracts import EnvSecretResolver, SecretResolver, parse_secret_ref
from adapters.secrets import DEFAULT_KEYRING_SERVICE_PREFIX
from adapters.transport import HttpProbeCallable, is_valid_http_endpoint
from mprovenAI.harness.runtime_policy import redact_payload_values

from .discovery import DEFAULT_LOCAL_PROBE_TIMEOUT_SECONDS, EnvGetter
from .namespace import live_onboarding
from .ollama import _partition_slots_by_runtime
from .slots import _normalize_model_entries

InputCallable = Callable[[str], str]
SecretInputCallable = Callable[[str], str]
KeyringSetterCallable = Callable[[str, str, str], None]
OutputCallable = Callable[[str], None]


def _emit(output_fn: OutputCallable, line: str) -> None:
    output_fn(str(redact_payload_values({"line": line}, redact_pii=True)["line"]))


def _default_keyring_setter(service: str, account: str, value: str) -> None:
    try:
        mod = importlib.import_module("keyring")
    except ModuleNotFoundError as exc:
        raise OSError("Python 'keyring' package absent; run 'pip install keyring'.") from exc
    set_pw = getattr(mod, "set_password", None)
    if not callable(set_pw):
        raise OSError("keyring module missing set_password callable")
    set_pw(service, account, value)


def _active_backend_options(
    secrets_catalog: Mapping[str, Any] | None,
    resolver: SecretResolver,
    doctor: Mapping[str, Any],
    opts: tuple[str, Any],
) -> list[dict[str, Any]]:
    env, profiles = opts
    options = live_onboarding("list_secret_backend_options")(
        secrets_catalog, environment=env, secret_resolver=resolver, onboarding_profiles=profiles
    )
    dmap = {str(item["adapter_id"]): item for item in doctor.get("secret_backends", [])}
    default_id = doctor.get("default_secret_backend")
    active = [
        {
            **opt,
            "recommended_default": default_id is not None and str(opt["adapter_id"]) == default_id,
            "available": bool(dmap.get(str(opt["adapter_id"]), {}).get("available", False)),
            "ready": bool(dmap.get(str(opt["adapter_id"]), {}).get("ready", False)),
        }
        for opt in options
        if str(opt.get("status")) == "active"
    ]
    active.sort(
        key=lambda b: (not b["recommended_default"], int(b["preference_rank"]), b["adapter_id"])
    )
    return active


def _select_from_menu(
    items: Sequence[Mapping[str, Any]], key: str, raw: str, allow_skip: bool = False
) -> dict[str, Any] | None:
    cleaned = raw.strip()
    if allow_skip and cleaned.lower() == "skip":
        return None
    if cleaned.isdigit() and 1 <= int(cleaned) <= len(items):
        return dict(items[int(cleaned) - 1])
    if cleaned:
        for item in items:
            if str(item[key]).lower() == cleaned.lower():
                return dict(item)
    return dict(items[0])


def _discover_cloud_targets(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    doctor: Mapping[str, Any],
    opts: tuple[Any, Mapping[str, str] | None, Mapping[str, str] | None],
    *,
    include_unconfigured_templates: bool = False,
) -> list[dict[str, Any]]:
    """Return ready-endpoint cloud targets first unless template-only slots are requested."""
    profiles, ep_ov, ref_ov = opts
    _, _, cloud_slots = _partition_slots_by_runtime(
        models_catalog, live_onboarding("load_onboarding_profiles_map")(profiles)
    )
    cloud_ids = {str(s["model_id"]) for s in cloud_slots}
    ready_cloud = set(map(str, doctor.get("ready_cloud_slots", [])))
    targets: list[dict[str, Any]] = []
    for entry in _normalize_model_entries(models_catalog):
        mid = str(entry["model_id"])
        raw_ref = str((ref_ov or {}).get(mid) or entry.get("secret_ref") or "").strip()
        if mid not in cloud_ids or not raw_ref:
            continue
        try:
            parsed = parse_secret_ref(raw_ref)
        except ValueError:
            continue
        ep = str((ep_ov or {}).get(mid) or entry.get("endpoint_url") or "").strip()
        targets.append(
            {
                "model_id": mid,
                "scope": parsed.scope,
                "key_name": parsed.key_name,
                "has_endpoint": is_valid_http_endpoint(ep),
                "ready": mid in ready_cloud,
            }
        )
    targets.sort(key=lambda item: (item["ready"], not item["has_endpoint"], item["model_id"]))
    configured = [item for item in targets if item["has_endpoint"]]
    return configured if (not include_unconfigured_templates and configured) else targets


def _setup_keyring_backend(
    target_ref: str, sub: SecretResolver | None, steps: list[str], io_ctx: Mapping[str, Any]
) -> dict[str, Any]:
    parsed = parse_secret_ref(target_ref)
    kr_fn = getattr(sub, "expected_service_and_account", None)
    default_pair = (f"{DEFAULT_KEYRING_SERVICE_PREFIX}:{parsed.scope}", parsed.key_name)
    service, account = kr_fn(target_ref) if callable(kr_fn) else default_pair
    raw_val = str(io_ctx["secret_in"](f"Enter API key for {target_ref} (Enter to skip): ")).strip()
    stored, err = False, None
    if raw_val:
        try:
            io_ctx["set_kr"](service, account, raw_val)
            stored = True
            _emit(io_ctx["emit"], f"Stored credential in OS keyring ({service} / {account}).")
        except (OSError, RuntimeError) as exc:
            err = str(exc)
            _emit(io_ctx["emit"], f"OS keyring storage pending: {err}")
    return {
        "backend_mode": "os_keychain",
        "service": service,
        "account": account,
        "credential_stored": stored,
        "error": err,
        "cli_hint": f"python -m keyring set {service} {account}",
        "setup_steps": steps,
    }


def _setup_env_backend(
    target_ref: str, sub: SecretResolver | None, steps: list[str], io_ctx: Mapping[str, Any]
) -> dict[str, Any]:
    parsed = parse_secret_ref(target_ref)
    env_fn = getattr(sub, "expected_env_var", None)
    fallback_var = f"MPROVENAI_SECRET_{parsed.scope.upper()}_{parsed.key_name.upper()}"
    var_name = str(env_fn(target_ref)) if callable(env_fn) else fallback_var
    present = bool((io_ctx["get_env"](var_name) or "").strip())
    ps_hint, sh_hint = f'$env:{var_name} = "<your-api-key>"', f'export {var_name}="<your-api-key>"'
    _emit(io_ctx["emit"], f"Session var {var_name}: {'set' if present else 'unset'}.")
    _emit(io_ctx["emit"], f"PowerShell: {ps_hint} | POSIX: {sh_hint}")
    return {
        "backend_mode": "process_env_ephemeral",
        "expected_env_var": var_name,
        "env_var_present": present,
        "credential_stored": False,
        "export_hints": {"powershell": ps_hint, "posix": sh_hint},
        "setup_steps": steps,
    }


def _setup_vault_backend(
    backend: Mapping[str, Any],
    target_ref: str,
    sub: SecretResolver | None,
    io_ctx: Mapping[str, Any],
) -> dict[str, Any]:
    steps, out = list(backend.get("setup_steps", [])), io_ctx["emit"]
    item_fn = getattr(sub, "expected_item_name", None)
    base: dict[str, Any] = {
        "credential_stored": False,
        "verification_command_hint": backend.get("verification_command_hint"),
        "setup_steps": steps,
    }
    if callable(item_fn):
        item_name = str(item_fn(target_ref))
        bw_set = bool((io_ctx["get_env"]("BW_SESSION") or "").strip())
        check_fn = getattr(sub, "check_backend_readiness", None)
        readiness = dict(check_fn()) if callable(check_fn) else {}
        v_st = readiness.get("vault_status", "checked")
        _emit(out, f"Vault item: {item_name} | BW_SESSION: {'set' if bw_set else 'unset'} ({v_st})")
        for line in steps:
            _emit(out, f"  - {line}")
        return {
            **base,
            "backend_mode": "password_manager",
            "expected_item_name": item_name,
            "bw_session_set": bw_set,
            "readiness": readiness,
        }
    boundary = str(backend.get("storage_boundary", "external_vault"))
    _emit(out, f"Cataloged backend '{backend['adapter_id']}' ({boundary}) for {target_ref}.")
    for line in steps:
        _emit(out, f"  - {line}")
    return {**base, "backend_mode": boundary, "target_secret_ref": target_ref}


def _configure_selected_backend(
    backend: Mapping[str, Any], target_ref: str, resolver: SecretResolver, io_ctx: Mapping[str, Any]
) -> dict[str, Any]:
    aid = str(backend["adapter_id"])
    boundary = str(backend.get("storage_boundary", "external_vault"))
    steps = list(backend.get("setup_steps", []))
    get_res = getattr(resolver, "get_resolver", None)
    sub = get_res(aid) if callable(get_res) else (resolver if resolver.adapter_id == aid else None)
    if boundary == "os_keychain" or callable(getattr(sub, "expected_service_and_account", None)):
        return _setup_keyring_backend(target_ref, sub, steps, io_ctx)
    if boundary == "process_env_ephemeral" or callable(getattr(sub, "expected_env_var", None)):
        return _setup_env_backend(target_ref, sub, steps, io_ctx)
    return _setup_vault_backend(backend, target_ref, sub, io_ctx)


def _prompt_selections(
    initial: Mapping[str, Any],
    backends: Sequence[Mapping[str, Any]],
    targets: Sequence[Mapping[str, Any]],
    io_ctx: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    out = io_ctx["emit"]
    loc = ", ".join(initial.get("ready_local_slots", [])) or "offline"
    cld = ", ".join(initial.get("ready_cloud_slots", [])) or "pending"
    _emit(out, f"Runtime status: {initial['status']} | local: {loc} | cloud: {cld}.")
    _emit(out, "Active secret backends (ordered by catalog preference_rank / override):")
    for idx, b in enumerate(backends, start=1):
        tag = ", top-ranked" if b["recommended_default"] else ""
        st = "ready" if b["ready"] else "setup needed"
        _emit(out, f"  {idx}. {b['adapter_id']} (rank {b['preference_rank']}{tag}, {st})")
    b_prompt = f"Select backend [1-{len(backends)} or id, Enter={backends[0]['adapter_id']}]: "
    chosen = _select_from_menu(backends, "adapter_id", str(io_ctx["read_in"](b_prompt)))
    assert chosen is not None
    if not targets:
        _emit(out, "Zero cloud slots require external credentials in this catalog.")
        return chosen, None
    slot_kind = (
        "Ready-endpoint" if all(item.get("has_endpoint") for item in targets) else "Configurable"
    )
    _emit(out, f"{slot_kind} cloud slots (ordered dynamically from catalogs/):")
    for idx, s in enumerate(targets, start=1):
        ref = f"secret://{chosen['adapter_id']}/{s['scope']}/{s['key_name']}"
        rank_label = "top-ranked" if idx == 1 else f"rank {idx}"
        st = "ready" if s["ready"] else "pending"
        _emit(out, f"  {idx}. {s['model_id']} ({rank_label}, {ref}, {st})")
    s_prompt = f"Select slot [1-{len(targets)}, id, 'skip', Enter={targets[0]['model_id']}]: "
    return chosen, _select_from_menu(targets, "model_id", str(io_ctx["read_in"](s_prompt)), True)


def run_guided_setup(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    preferred_secret_backend: str | None = None,
    input_fn: InputCallable | None = None,
    secret_input_fn: SecretInputCallable | None = None,
    keyring_setter: KeyringSetterCallable | None = None,
    probe_transport: HttpProbeCallable | None = None,
    secret_resolver: SecretResolver | None = None,
    env_getter: EnvGetter | None = None,
    output_fn: OutputCallable | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run an interactive catalog-driven setup wizard with post-setup redacted verification."""
    get_env, env = env_getter or os.environ.get, str(kwargs.get("environment") or "local")
    io_ctx: dict[str, Any] = {
        "emit": output_fn or print,
        "read_in": input_fn or input,
        "secret_in": secret_input_fn or getpass.getpass,
        "set_kr": keyring_setter or _default_keyring_setter,
        "get_env": get_env,
    }
    build_reg = live_onboarding("build_default_secret_resolver_registry")
    resolver: SecretResolver = secret_resolver or build_reg(
        secrets_catalog=secrets_catalog, env_resolver=EnvSecretResolver(env_getter=get_env)
    )
    doctor_kw: dict[str, Any] = {
        **kwargs,
        "secrets_catalog": secrets_catalog,
        "onboarding_profiles": onboarding_profiles,
        "environment": env,
        "probe_transport": probe_transport,
        "secret_resolver": resolver,
        "env_getter": get_env,
        "timeout_seconds": int(kwargs.get("timeout_seconds", DEFAULT_LOCAL_PROBE_TIMEOUT_SECONDS)),
    }
    run_doc = live_onboarding("run_runtime_doctor")
    initial = run_doc(
        models_catalog, preferred_secret_backend=preferred_secret_backend, **doctor_kw
    )
    backends = _active_backend_options(
        secrets_catalog, resolver, initial, (env, onboarding_profiles)
    )
    if not backends:
        raise ValueError("secrets catalog contains zero active secret backends for guided setup")
    ep_ov, ref_ov = kwargs.get("endpoint_url_overrides"), kwargs.get("secret_ref_overrides")
    targets = _discover_cloud_targets(
        models_catalog,
        initial,
        (onboarding_profiles, ep_ov, ref_ov),
        include_unconfigured_templates=bool(kwargs.get("include_unconfigured_templates", False)),
    )
    chosen, slot = _prompt_selections(initial, backends, targets, io_ctx)
    selected_id = str(chosen["adapter_id"])
    target_slot_id, target_ref, setup_res, verify_res = None, None, None, None
    if slot is not None:
        target_slot_id = str(slot["model_id"])
        target_ref = f"secret://{selected_id}/{slot['scope']}/{slot['key_name']}"
        setup_res = _configure_selected_backend(chosen, target_ref, resolver, io_ctx)
        if secrets_catalog is not None:
            v_kw = {
                "adapter_id": selected_id,
                "scope": str(slot["scope"]),
                "key_name": str(slot["key_name"]),
                "secrets_catalog": secrets_catalog,
                "secret_resolver": resolver,
                "environment": env,
                "probe_resolve": True,
            }
            verify_res = live_onboarding("verify_guided_secret_onboarding")(**v_kw)
    post = run_doc(models_catalog, preferred_secret_backend=selected_id, **doctor_kw)
    ready_str = ", ".join(post["ready_slots"]) or "pending"
    _emit(io_ctx["emit"], f"Post-setup: {post['status']} | ready: {ready_str}.")
    keys = ("adapter_id", "preference_rank", "recommended_default", "ready")
    summary = {
        "status": post["status"],
        "ready": bool(post["ready"]),
        "selected_secret_backend": selected_id,
        "target_slot_id": target_slot_id,
        "target_secret_ref": target_ref,
        "credential_stored": bool((setup_res or {}).get("credential_stored", False)),
        "active_secret_backends": [{k: b[k] for k in keys} for b in backends],
        "backend_setup": setup_res,
        "secret_verification": verify_res,
        "initial_doctor": initial,
        "post_setup_doctor": post,
        "usage_snapshot": post["usage_snapshot"],
        "next_steps": list(post["next_steps"]),
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(summary, redact_pii=True))
