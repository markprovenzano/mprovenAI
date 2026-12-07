"""Isolated edge-side guided onboarding, Ollama readiness prompting, and verification helpers.

Lives strictly outside ``src/mprovenAI/`` under ``adapters/`` so core harness and pure
projection modules retain zero adapter imports. Combines declarative onboarding presets,
``catalogs/models.json``, and ``catalogs/secrets.json`` with ``GenericCatalogModelAdapter``
and multi-backend ``SecretResolver`` implementations to provide plain-English setup
walkthroughs, explicit Ollama availability prompting, and redacted readiness checks.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.contracts import (
    REDACTED_SECRET_PLACEHOLDER,
    ModelInvocationResponse,
    SecretResolver,
    build_guided_secret_ref,
    build_routed_step_handler,
    load_model_capabilities_map,
    load_onboarding_profiles_map,
    validate_secret_ref_setup,
)
from adapters.secrets import (
    build_default_secret_resolver_registry,
    list_secret_backend_options,
)
from adapters.transport import (
    GenericCatalogModelAdapter,
    HttpProbeCallable,
    HttpTransportCallable,
)


def _normalize_model_entries(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    """Normalize a models catalog root dict or sequence into a list of slot mappings."""
    raw = (
        models_catalog.get("models", [])
        if isinstance(models_catalog, Mapping)
        else list(models_catalog)
    )
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, Mapping) and entry.get("model_id")]


def _slot_capability_labels(
    entry: Mapping[str, Any],
    capabilities_map: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve declarative capability labels from inline entry or ``model_capabilities.json``."""
    inline = entry.get("capability_labels")
    if isinstance(inline, Mapping):
        return dict(inline)
    model_id = str(entry.get("model_id", "")).strip()
    if capabilities_map and model_id in capabilities_map:
        return dict(capabilities_map[model_id])
    return {}


def _slot_onboarding_profile(
    entry: Mapping[str, Any],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> Mapping[str, Any]:
    """Resolve centralized onboarding profile for ``entry`` with legacy inline fallback."""
    inline = entry.get("onboarding_profile")
    if isinstance(inline, Mapping):
        return inline
    model_id = str(entry.get("model_id", "")).strip()
    if profiles_map and ("models.json", model_id) in profiles_map:
        return profiles_map[("models.json", model_id)]
    return {}


def _slot_default_upstream_model(
    entry: Mapping[str, Any],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> str | None:
    """Resolve the default upstream model identifier from the slot or centralized profile."""
    direct = entry.get("upstream_model")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    profile = _slot_onboarding_profile(entry, profiles_map)
    hint = profile.get("default_upstream_model")
    if isinstance(hint, str) and hint.strip():
        return hint.strip()
    return None


def _matches_slot_capability_filters(  # noqa: PLR0913
    entry: Mapping[str, Any],
    *,
    label_map: Mapping[str, Any],
    workflow_role: str | None,
    runtime_class: str | None,
    provider_family: str | None,
    capability: str | None,
    delegation_tier: str | None,
) -> bool:
    """Return True when ``entry`` satisfies all non-None declarative capability filters."""
    if workflow_role is not None:
        roles = label_map.get("workflow_roles", [])
        if not isinstance(roles, list) or workflow_role not in roles:
            return False
    if runtime_class is not None and label_map.get("runtime_class") != runtime_class:
        return False
    if provider_family is not None and label_map.get("provider_family") != provider_family:
        return False
    if capability is not None:
        caps = entry.get("capabilities", [])
        if not isinstance(caps, list) or capability not in caps:
            return False
    return delegation_tier is None or entry.get("delegation_tier") == delegation_tier


def list_model_slots_by_capability(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    workflow_role: str | None = None,
    runtime_class: str | None = None,
    provider_family: str | None = None,
    capability: str | None = None,
    delegation_tier: str | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Filter and summarize model slots using normalized ``model_capabilities.json`` and tags."""
    capabilities_map = load_model_capabilities_map(model_capabilities)
    profiles_map = load_onboarding_profiles_map(onboarding_profiles)
    matches: list[dict[str, Any]] = []
    for entry in _normalize_model_entries(models_catalog):
        labels = _slot_capability_labels(entry, capabilities_map)
        if not _matches_slot_capability_filters(
            entry,
            label_map=labels,
            workflow_role=workflow_role,
            runtime_class=runtime_class,
            provider_family=provider_family,
            capability=capability,
            delegation_tier=delegation_tier,
        ):
            continue
        matches.append(
            {
                "model_id": str(entry["model_id"]),
                "provider": str(entry.get("provider", "")),
                "adapter_type": str(entry.get("adapter_type", "")),
                "endpoint_url": entry.get("endpoint_url"),
                "default_upstream_model": _slot_default_upstream_model(entry, profiles_map),
                "secret_ref": entry.get("secret_ref"),
                "delegation_tier": entry.get("delegation_tier"),
                "capabilities": list(entry.get("capabilities", [])),
                "capability_labels": labels,
                "status": str(entry.get("status", "planned")),
                "description": str(entry.get("description", "")),
            }
        )
    return matches


def _merge_slot_headers(
    target: Mapping[str, Any],
    extra_headers: Mapping[str, str] | None,
) -> dict[str, str] | None:
    """Merge optional caller headers onto a slot's declared ``default_headers``."""
    if not isinstance(extra_headers, Mapping) or not extra_headers:
        return None
    raw_defaults = target.get("default_headers")
    merged = dict(raw_defaults) if isinstance(raw_defaults, Mapping) else {}
    for key, value in extra_headers.items():
        merged[str(key).strip()] = str(value).strip()
    return merged


def _apply_optional_slot_string(
    effective: dict[str, Any],
    key: str,
    value: str | None,
) -> None:
    """Assign a trimmed non-blank string override onto ``effective[key]``."""
    if isinstance(value, str) and value.strip():
        effective[key] = value.strip()


def resolve_model_slot_profile(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    model_id: str,
    *,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
    secret_ref_override: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    user_agent: str | None = None,
    model_capabilities: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    onboarding_profiles: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return an effective copy of one catalog slot applying normalized defaults and overrides."""
    cleaned_id = model_id.strip()
    target = next(
        (
            entry
            for entry in _normalize_model_entries(models_catalog)
            if str(entry.get("model_id", "")).strip() == cleaned_id
        ),
        None,
    )
    if target is None:
        raise KeyError(f"model slot {cleaned_id!r} absent from models catalog")
    capabilities_map = load_model_capabilities_map(model_capabilities)
    profiles_map = load_onboarding_profiles_map(onboarding_profiles)
    effective = dict(target)
    _apply_optional_slot_string(effective, "endpoint_url", endpoint_url_override)
    _apply_optional_slot_string(
        effective,
        "upstream_model",
        upstream_model_override or _slot_default_upstream_model(target, profiles_map),
    )
    _apply_optional_slot_string(effective, "secret_ref", secret_ref_override)
    _apply_optional_slot_string(effective, "user_agent", user_agent)
    merged_headers = _merge_slot_headers(target, extra_headers)
    if merged_headers is not None:
        effective["default_headers"] = merged_headers
    labels = _slot_capability_labels(target, capabilities_map)
    if labels:
        effective["capability_labels"] = labels
    return effective


def _partition_slots_by_runtime(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """Split cataloged models into Ollama, alternate local, and cloud/routed slot lists."""
    resolved_profiles = (
        profiles_map if profiles_map is not None else load_onboarding_profiles_map(None)
    )
    ollama_slots: list[Mapping[str, Any]] = []
    alternate_local_slots: list[Mapping[str, Any]] = []
    cloud_slots: list[Mapping[str, Any]] = []
    for entry in _normalize_model_entries(models_catalog):
        adapter_type = str(entry.get("adapter_type", "")).strip()
        profile = _slot_onboarding_profile(entry, resolved_profiles)
        mode = str(profile.get("deployment_mode", "")).strip()
        if adapter_type == "ollama":
            ollama_slots.append(entry)
        elif mode == "local_endpoint" or str(entry.get("privacy_tier", "")) == "local_only":
            alternate_local_slots.append(entry)
        else:
            cloud_slots.append(entry)
    return ollama_slots, alternate_local_slots, cloud_slots


def _build_ollama_prompt_choices(
    ollama_ids: Sequence[str],
    alternate_local_ids: Sequence[str],
    cloud_ids: Sequence[str],
    secret_options: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build affirmative plain-English runtime path choices for end-user setup."""
    preferred = next(
        (opt["adapter_id"] for opt in secret_options if opt.get("recommended_tier") == "preferred"),
        secret_options[0]["adapter_id"] if secret_options else "bitwarden",
    )
    fast_paths = [
        str(opt["adapter_id"])
        for opt in secret_options
        if opt.get("recommended_tier") == "fast_path"
    ]
    fast_label = ", ".join(fast_paths) if fast_paths else "os_keyring, local_env"
    return [
        {
            "choice_id": "local_ollama",
            "label": "Use Local Ollama (Private, Zero API Keys)",
            "when_to_choose": "Select when Ollama is already installed and running locally.",
            "candidate_model_slots": list(ollama_ids),
            "requires_secret_store": False,
        },
        {
            "choice_id": "start_local_ollama",
            "label": "Install or Start Ollama First",
            "when_to_choose": (
                "Select to install Ollama, start 'ollama serve', pull a model tag, and re-check."
            ),
            "candidate_model_slots": list(ollama_ids),
            "requires_secret_store": False,
        },
        {
            "choice_id": "alternate_local_server",
            "label": "Use Another Local OpenAI-Compatible Server (LM Studio, vLLM, llama.cpp)",
            "when_to_choose": (
                "Select when another local inference server is running on your workstation."
            ),
            "candidate_model_slots": list(alternate_local_ids),
            "requires_secret_store": False,
        },
        {
            "choice_id": "cloud_fallback",
            "label": "Use a Cloud or Routed Model with an External Secret Store",
            "when_to_choose": (
                f"Select when running without local Ollama; store credentials safely outside Git "
                f"using preferred '{preferred}' or fast-path backends ({fast_label})."
            ),
            "candidate_model_slots": list(cloud_ids),
            "requires_secret_store": True,
        },
    ]


def _resolve_ollama_endpoint(
    ollama_slots: Sequence[Mapping[str, Any]],
    endpoint_url_override: str | None,
) -> str:
    """Resolve the candidate Ollama endpoint URL from user override or catalog slot."""
    if isinstance(endpoint_url_override, str) and endpoint_url_override.strip():
        return endpoint_url_override.strip()
    if ollama_slots:
        return str(ollama_slots[0].get("endpoint_url") or "http://localhost:11434/v1")
    return "http://localhost:11434/v1"


def _summarize_ollama_state(
    available: bool | None,
    *,
    primary_endpoint: str,
    cloud_ids: Sequence[str],
    endpoint_probe: Mapping[str, Any] | None,
) -> tuple[str, str, str]:
    """Return ``(status, recommended_path, guidance)`` for an Ollama readiness assessment."""
    if available is None:
        return (
            "prompt_required",
            "prompt_user",
            (
                "Confirm whether Ollama is running locally ahead of selecting a model path. "
                "You can use local Ollama, another local OpenAI-compatible server, or a cloud slot "
                "backed by Bitwarden (preferred), OS keyring, or local_env."
            ),
        )
    if available:
        discovered = endpoint_probe.get("discovered_models", []) if endpoint_probe else []
        model_note = f" Discovered local models: {', '.join(discovered)}." if discovered else ""
        return (
            "local_ready",
            "local_ollama",
            (
                f"Local Ollama is available at {primary_endpoint}.{model_note} "
                "Proceed with local Ollama slots for private, zero-API-key execution, and "
                "optionally add a cloud fallback slot for high-stakes tasks."
            ),
        )
    recommended = "cloud_fallback" if cloud_ids else "alternate_local_server"
    return (
        "fallback_recommended",
        recommended,
        (
            f"Ollama is currently offline or absent at {primary_endpoint}. "
            "You can start Ollama ('ollama serve'), point to another local OpenAI-compatible "
            "server (LM Studio, vLLM, llama.cpp), or proceed cleanly with a cloud slot using "
            "Bitwarden (preferred), OS keyring, or ephemeral local_env credentials."
        ),
    )


def assess_ollama_readiness(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    ollama_running: bool | None = None,
    probe_endpoint: bool = False,
    endpoint_url_override: str | None = None,
    health_path: str | None = None,
    health_paths: Sequence[str] | None = None,
    probe_transport: HttpProbeCallable | None = None,
    environment: str = "local",
) -> dict[str, Any]:
    """Explicitly check or prompt on Ollama availability and offer local vs. cloud paths.

    Checks Ollama readiness declaratively from ``catalogs/models.json`` without assuming
    Ollama is installed or running. Callers may pass ``ollama_running`` from an interactive
    prompt, enable ``probe_endpoint=True`` for an opt-in redacted HTTP GET probe, or leave
    both unset to receive a structured ``prompt_required`` decision card.
    """
    ollama_slots, alt_local_slots, cloud_slots = _partition_slots_by_runtime(models_catalog)
    ollama_ids = [str(slot["model_id"]) for slot in ollama_slots]
    alt_local_ids = [str(slot["model_id"]) for slot in alt_local_slots]
    cloud_ids = [str(slot["model_id"]) for slot in cloud_slots]
    secret_options = list_secret_backend_options(secrets_catalog, environment=environment)
    choices = _build_ollama_prompt_choices(ollama_ids, alt_local_ids, cloud_ids, secret_options)
    primary_endpoint = _resolve_ollama_endpoint(ollama_slots, endpoint_url_override)
    prompt_question = (
        f"Is Ollama currently installed and running on your machine ({primary_endpoint})? "
        "Confirm local availability or pick an alternate local or cloud path."
    )

    endpoint_probe: dict[str, Any] | None = None
    available: bool | None = ollama_running
    if available is None and probe_endpoint and ollama_slots:
        adapter = GenericCatalogModelAdapter.for_catalog_models(
            models_catalog,
            http_probe=probe_transport,
        )
        endpoint_probe = adapter.probe_endpoint_reachability(
            ollama_slots[0],
            endpoint_url_override=endpoint_url_override,
            health_path=health_path,
            health_paths=health_paths,
            probe_transport=probe_transport,
        )
        available = bool(endpoint_probe["reachable"])

    status, recommended_path, guidance = _summarize_ollama_state(
        available,
        primary_endpoint=primary_endpoint,
        cloud_ids=cloud_ids,
        endpoint_probe=endpoint_probe,
    )
    return {
        "status": status,
        "ollama_assumed_running": False,
        "ollama_available": available,
        "endpoint_url": primary_endpoint,
        "prompt_question": prompt_question,
        "recommended_path": recommended_path,
        "ollama_slots": ollama_ids,
        "alternate_local_slots": alt_local_ids,
        "cloud_fallback_slots": cloud_ids,
        "endpoint_probe": endpoint_probe,
        "choices": choices,
        "guidance": guidance,
    }


def build_end_user_setup_walkthrough(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    *,
    ollama_running: bool | None = None,
    probe_ollama: bool = False,
    endpoint_url_override: str | None = None,
    health_paths: Sequence[str] | None = None,
    probe_transport: HttpProbeCallable | None = None,
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
) -> dict[str, Any]:
    """Build a complete non-technical step-by-step setup walkthrough from live catalogs."""
    readiness = assess_ollama_readiness(
        models_catalog,
        secrets_catalog=secrets_catalog,
        ollama_running=ollama_running,
        probe_endpoint=probe_ollama,
        endpoint_url_override=endpoint_url_override,
        health_paths=health_paths,
        probe_transport=probe_transport,
        environment=environment,
    )
    active_resolver = (
        secret_resolver
        if secret_resolver is not None
        else build_default_secret_resolver_registry(secrets_catalog=secrets_catalog)
    )
    secret_options = list_secret_backend_options(
        secrets_catalog,
        environment=environment,
        secret_resolver=active_resolver,
    )
    preferred_backend = next(
        (opt["adapter_id"] for opt in secret_options if opt.get("recommended_tier") == "preferred"),
        secret_options[0]["adapter_id"] if secret_options else None,
    )
    fast_path_backends = [
        str(opt["adapter_id"])
        for opt in secret_options
        if opt.get("recommended_tier") == "fast_path"
    ]

    steps = [
        {
            "step_number": 1,
            "title": "Prepare Your Local Workspace Environment",
            "summary": (
                "Create or activate the project-local .venv and run deterministic gates so your "
                "workspace starts in a verified baseline state."
            ),
            "commands": [
                "python -m venv .venv",
                ".venv\\Scripts\\python.exe -m pip install -e . --group dev",
                "PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates",
            ],
        },
        {
            "step_number": 2,
            "title": "Check Ollama Availability and Pick Local vs. Cloud Path",
            "summary": readiness["prompt_question"],
            "status": readiness["status"],
            "recommended_path": readiness["recommended_path"],
            "guidance": readiness["guidance"],
        },
        {
            "step_number": 3,
            "title": "Configure External Secret Storage for Cloud or Routed Models",
            "summary": (
                f"Skip this step for local-only Ollama runs. For cloud slots, select "
                f"'{preferred_backend}' (preferred encrypted vault) or fast-path backends "
                f"({', '.join(fast_path_backends)}) for quick Point A to Point B testing while "
                "keeping raw keys strictly outside Git, catalogs, logs, and telemetry."
            ),
            "preferred_backend": preferred_backend,
            "fast_path_backends": fast_path_backends,
        },
        {
            "step_number": 4,
            "title": "Run Redacted Dry-Run Verification and Your First Microstep",
            "summary": (
                "Verify secret:// setup via verify_guided_secret_onboarding, confirm slot "
                "readiness via verify_guided_model_onboarding, and run your first harness "
                "microstep via build_live_execution_handler."
            ),
            "commands": [
                "PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v",
            ],
        },
    ]

    return {
        "walkthrough_version": "0.1.0",
        "environment": environment,
        "ollama_readiness": readiness,
        "preferred_secret_backend": preferred_backend,
        "fast_path_secret_backends": fast_path_backends,
        "secret_backend_options": secret_options,
        "steps": steps,
        "safety_guarantees": [
            "Ollama availability is checked explicitly before selecting local execution.",
            "Raw API keys stay strictly inside external secret stores behind SecretValue.",
            "Deterministic gates validate every step ahead of any disk Ledger commit.",
        ],
    }


def build_non_technical_onboarding_guide(
    preset: Mapping[str, Any],
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Format a clear, plain-English onboarding guide for a catalog preset."""
    questions: list[dict[str, Any]] = []
    for spec in preset.get("required_user_inputs", []):
        if not isinstance(spec, Mapping):
            continue
        questions.append(
            {
                "field_name": str(spec.get("field_name", "")),
                "label": str(spec.get("label", "")),
                "hint": str(spec.get("prompt_hint", "")),
                "example": str(spec.get("example", "")),
                "required": bool(spec.get("required", True)),
            }
        )

    secret_options = (
        list_secret_backend_options(secrets_catalog) if preset.get("requires_secret_ref") else []
    )
    payload_template = preset.get("payload_template", {})
    is_ollama_preset = str(preset.get("preset_id", "")) == "local_ollama_model" or (
        isinstance(payload_template, Mapping)
        and str(payload_template.get("adapter_type", "")) == "ollama"
    )
    readiness_prompt = (
        "Check whether Ollama is installed and running locally ahead of saving; if Ollama is "
        "absent or offline, choose local_openai_compatible_model or cloud_routed_model instead."
        if is_ollama_preset
        else None
    )

    return {
        "preset_id": str(preset.get("preset_id", "")),
        "title": str(preset.get("title", "")),
        "summary": str(preset.get("summary", "")),
        "target_catalog": str(preset.get("target_catalog", "")),
        "verification_profile_id": str(preset.get("verification_profile_id", "")),
        "steps": [str(step) for step in preset.get("plain_english_steps", [])],
        "questions": questions,
        "secret_store_options": secret_options,
        "readiness_prompt": readiness_prompt,
        "safety_guarantees": [
            (
                "Raw API keys and credentials remain strictly in your chosen external store "
                "outside Git."
            ),
            (
                "Every candidate entry starts as planned and passes deterministic schema and "
                "redaction checks."
            ),
        ],
    }


def _extract_lookup_hints(
    secret_ref: str,
    adapter_id: str | None,
    secret_resolver: SecretResolver | None,
) -> tuple[str | None, str | None]:
    """Extract optional ``(expected_env_var, expected_lookup_hint)`` without revealing secrets."""
    if secret_resolver is None:
        return None, None
    get_fn = getattr(secret_resolver, "get_resolver", None)
    target = (
        get_fn(adapter_id)
        if callable(get_fn) and isinstance(adapter_id, str) and adapter_id
        else secret_resolver
    )
    if target is None:
        return None, None
    hints: tuple[str | None, str | None] = (None, None)
    try:
        env_fn = getattr(target, "expected_env_var", None)
        item_fn = getattr(target, "expected_item_name", None)
        kr_fn = getattr(target, "expected_service_and_account", None)
        if callable(env_fn):
            env_var = str(env_fn(secret_ref))
            hints = (env_var, f"env:{env_var}")
        elif callable(item_fn):
            hints = (None, f"bitwarden_item:{item_fn(secret_ref)}")
        elif callable(kr_fn):
            service, account = kr_fn(secret_ref)
            hints = (None, f"os_keyring:{service}/{account}")
    except ValueError:
        hints = (None, None)
    return hints


def verify_guided_secret_onboarding(  # noqa: PLR0913
    *,
    adapter_id: str,
    scope: str,
    key_name: str,
    secrets_catalog: Mapping[str, Any],
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
    probe_resolve: bool = False,
) -> dict[str, Any]:
    """Build and verify a logical ``secret://`` reference with redacted plain-English guidance."""
    try:
        secret_ref = build_guided_secret_ref(
            adapter_id,
            scope,
            key_name,
            secrets_catalog=secrets_catalog,
        )
    except ValueError:
        return {
            "ready": False,
            "resolved": False,
            "secret_ref": REDACTED_SECRET_PLACEHOLDER,
            "adapter_id": None,
            "environment": environment,
            "expected_env_var": None,
            "expected_lookup_hint": None,
            "setup_steps": [],
            "errors": [
                "invalid secret reference components; supply a cataloged adapter_id from "
                "catalogs/secrets.json with alphanumeric scope and key_name labels outside raw keys"
            ],
            "guidance": (
                "Choose a backend from catalogs/secrets.json and supply short logical names "
                "for scope and key_name while keeping raw credentials outside Git."
            ),
        }

    result = validate_secret_ref_setup(
        secret_ref,
        secrets_catalog=secrets_catalog,
        secret_resolver=secret_resolver,
        environment=environment,
        probe_resolve=probe_resolve,
    )
    env_var_hint, lookup_hint = _extract_lookup_hints(
        secret_ref,
        result.adapter_id,
        secret_resolver,
    )

    return {
        "ready": result.ready,
        "resolved": result.resolved,
        "secret_ref": result.secret_ref,
        "adapter_id": result.adapter_id,
        "environment": result.environment,
        "expected_env_var": env_var_hint,
        "expected_lookup_hint": lookup_hint,
        "setup_steps": list(result.setup_steps),
        "errors": list(result.errors),
        "guidance": result.guidance,
    }


def verify_guided_model_onboarding(  # noqa: PLR0913
    model_entry: Mapping[str, Any],
    *,
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    secrets_catalog: Mapping[str, Any],
    secret_resolver: SecretResolver | None = None,
    environment: str = "local",
    probe_secret: bool = False,
    endpoint_url_override: str | None = None,
    upstream_model_override: str | None = None,
    secret_ref_override: str | None = None,
    probe_endpoint: bool = False,
    health_path: str | None = None,
    health_paths: Sequence[str] | None = None,
    extra_headers: Mapping[str, str] | None = None,
    user_agent: str | None = None,
    probe_transport: HttpProbeCallable | None = None,
) -> dict[str, Any]:
    """Verify edge transport, external secret, and optional endpoint reachability readiness."""
    adapter = GenericCatalogModelAdapter.for_catalog_models(
        models_catalog,
        http_probe=probe_transport,
    )
    return adapter.check_slot_onboarding_readiness(
        model_entry,
        secret_resolver=secret_resolver,
        secrets_catalog=secrets_catalog,
        environment=environment,
        probe_secret=probe_secret,
        endpoint_url_override=endpoint_url_override,
        upstream_model_override=upstream_model_override,
        secret_ref_override=secret_ref_override,
        probe_endpoint=probe_endpoint,
        health_path=health_path,
        health_paths=health_paths,
        extra_headers=extra_headers,
        user_agent=user_agent,
        probe_transport=probe_transport,
    )


def build_live_execution_handler(  # noqa: PLR0913
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    secrets_catalog: Mapping[str, Any] | None = None,
    secret_resolver: SecretResolver | None = None,
    default_candidate_model_ids: Sequence[str] = (),
    output_schema: Mapping[str, Any] | None = None,
    environment: str = "local",
    upstream_model_overrides: Mapping[str, str] | None = None,
    endpoint_url_overrides: Mapping[str, str] | None = None,
    secret_ref_overrides: Mapping[str, str] | None = None,
    system_instruction: str | None = None,
    http_transport: HttpTransportCallable | None = None,
    on_response: Callable[[ModelInvocationResponse], None] | None = None,
    on_attempt: Callable[[dict[str, Any]], None] | None = None,
    usage_update_policy: Mapping[str, Any] | None = None,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Compose a catalog-routed live/mockable ``StepHandler`` strictly at the adapter edge."""
    adapter = GenericCatalogModelAdapter.for_catalog_models(
        models_catalog,
        http_transport=http_transport,
    )
    active_resolver: SecretResolver = (
        secret_resolver
        if secret_resolver is not None
        else build_default_secret_resolver_registry(secrets_catalog=secrets_catalog)
    )
    return build_routed_step_handler(
        models_catalog,
        adapter,
        default_candidate_model_ids=default_candidate_model_ids,
        secret_resolver=active_resolver,
        output_schema=output_schema,
        environment=environment,
        upstream_model_overrides=upstream_model_overrides,
        endpoint_url_overrides=endpoint_url_overrides,
        secret_ref_overrides=secret_ref_overrides,
        system_instruction=system_instruction,
        on_response=on_response,
        on_attempt=on_attempt,
        usage_update_policy=usage_update_policy,
    )
