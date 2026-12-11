"""Ollama readiness assessment and the end-user setup walkthrough."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.contracts import SecretResolver
from adapters.transport import HttpProbeCallable

from .namespace import live_onboarding
from .slots import _normalize_model_entries, _slot_onboarding_profile


def _partition_slots_by_runtime(
    models_catalog: Sequence[Mapping[str, Any]] | Mapping[str, Any],
    profiles_map: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    """Split cataloged models into Ollama, alternate local, and cloud/routed slot lists."""
    resolved_profiles = (
        profiles_map
        if profiles_map is not None
        else live_onboarding("load_onboarding_profiles_map")(None)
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
    secret_options = live_onboarding("list_secret_backend_options")(
        secrets_catalog, environment=environment
    )
    choices = _build_ollama_prompt_choices(ollama_ids, alt_local_ids, cloud_ids, secret_options)
    primary_endpoint = _resolve_ollama_endpoint(ollama_slots, endpoint_url_override)
    prompt_question = (
        f"Is Ollama currently installed and running on your machine ({primary_endpoint})? "
        "Confirm local availability or pick an alternate local or cloud path."
    )

    endpoint_probe: dict[str, Any] | None = None
    available: bool | None = ollama_running
    if available is None and probe_endpoint and ollama_slots:
        adapter = live_onboarding("GenericCatalogModelAdapter").for_catalog_models(
            models_catalog,
            http_probe=probe_transport,
        )
        probe_result: dict[str, Any] = adapter.probe_endpoint_reachability(
            ollama_slots[0],
            endpoint_url_override=endpoint_url_override,
            health_path=health_path,
            health_paths=health_paths,
            probe_transport=probe_transport,
        )
        endpoint_probe = probe_result
        available = bool(probe_result["reachable"])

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
    readiness = live_onboarding("assess_ollama_readiness")(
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
        else live_onboarding("build_default_secret_resolver_registry")(
            secrets_catalog=secrets_catalog
        )
    )
    secret_options = live_onboarding("list_secret_backend_options")(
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
