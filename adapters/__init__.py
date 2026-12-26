"""Isolated adapter boundary package outside ``src/mprovenAI/``.

Uses PEP 562 lazy attribute resolution so invoking CLI submodules such as
``python -m adapters.model_check`` or ``python -m adapters.dogfood`` avoids eager
submodule imports and keeps ``runpy`` free of ``RuntimeWarning`` noise.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from adapters.cli import (  # noqa: F401
        build_unified_cli_parser,
        run_unified_cli,
    )
    from adapters.contracts import (  # noqa: F401
        DEFAULT_ENV_SECRET_PREFIX,
        DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH,
        DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH,
        REDACTED_SECRET_PLACEHOLDER,
        SECRET_REF_PATTERN,
        SECRET_REF_SCHEME,
        AdapterTransportError,
        EnvSecretResolver,
        ModelAdapter,
        ModelInvocationRequest,
        ModelInvocationResponse,
        ParsedSecretRef,
        SecretResolver,
        SecretResolverRegistry,
        SecretSetupCheckResult,
        SecretValue,
        TelemetryExporter,
        TelemetryExportResult,
        build_fallback_step_handler,
        build_guided_secret_ref,
        build_model_request_from_catalog,
        build_roadblock_callback,
        build_routed_step_handler,
        build_step_handler_from_adapter,
        build_telemetry_callback,
        expand_catalog_fallback_chain,
        is_valid_secret_ref,
        load_model_capabilities_map,
        load_onboarding_profiles_map,
        parse_secret_ref,
        validate_model_onboarding_bundle,
        validate_secret_ref_setup,
    )
    from adapters.dogfood import (  # noqa: F401
        DEFAULT_MAX_CONTEXT_CHARS,
        CheckerLoopRunner,
        DrafterCallback,
        FileSnapshot,
        PatchApplyResult,
        PatchOperation,
        VerificationRunner,
        WorkspaceSnapshot,
        apply_patch_set,
        build_dogfood_arg_parser,
        build_dogfood_sandbox_policy,
        collect_target_file_context,
        draft_with_catalog_failover,
        extract_failure_summary,
        format_dogfood_summary,
        normalize_patch_operations,
        resolve_catalog_root,
        resolve_dogfood_retry_cap,
        rollback_workspace_snapshot,
        run_dogfood_builder_loop,
        run_dogfood_verification,
        validate_patch_path,
    )
    from adapters.eval_sweep import (  # noqa: F401
        DEFAULT_EVAL_HARNESS_ID,
        DEFAULT_MAX_CASES,
        DEFAULT_MAX_CONCURRENCY,
        DEFAULT_ROLES_CATALOG_PATH,
        DEFAULT_SKILLS_CATALOG_PATH,
        VALID_SWEEP_SCOPES,
        build_eval_cases,
        build_eval_sweep_arg_parser,
        build_routing_feedback_snapshot,
        derive_actionable_recommendations,
        digest_trajectory_jsonl,
        discover_sweep_slots,
        format_actionable_scoreboard,
        run_eval_sweep,
        summarize_sweep_results,
        write_routing_feedback_json,
    )
    from adapters.ingest import (  # noqa: F401
        DEFAULT_NEAR_DUPLICATE_THRESHOLD,
        DEFAULT_SIMILARITY_WARNING_THRESHOLD,
        PLANNED_SHARD_FILENAME,
        SUPPORTED_INGEST_ENTITIES,
        EntityCatalogSpec,
        build_ingest_arg_parser,
        check_candidate_duplicates,
        compute_entry_similarity,
        format_ingest_summary,
        ingest_candidate_batch,
        load_candidate_batch,
        sanitize_candidate_entry,
    )
    from adapters.model_check import (  # noqa: F401
        AUDIT_VERDICT_CHECKER_PROMPT,
        AUDIT_VERDICT_SCHEMA_PATH,
        AUDIT_VERDICT_SYSTEM_INSTRUCTION,
        DEFAULT_HARNESSES_CATALOG_PATH,
        DEFAULT_MODELS_CATALOG_PATH,
        DEFAULT_ROLE_SYSTEM_INSTRUCTIONS,
        DEFAULT_ROUTERS_CATALOG_PATH,
        DEFAULT_ROUTING_FEEDBACK_PATH,
        DEFAULT_SECRETS_CATALOG_PATH,
        append_trajectory_jsonl,
        build_metrics_rollup,
        classify_audit_verdict,
        classify_checker_agreement,
        evaluate_drafter_checker_gates,
        format_doctor_summary,
        format_model_check_summary,
        load_audit_verdict_schema,
        load_routing_feedback,
        looks_like_audit_verdict,
        rank_candidates_with_feedback,
        resolve_drafter_and_checker_slots,
        run_drafter_and_checker,
        run_drafter_checker_gate_loop,
        run_model_check,
        validate_audit_verdict,
    )
    from adapters.onboarding import (  # noqa: F401
        assess_ollama_readiness,
        build_end_user_setup_walkthrough,
        build_live_execution_handler,
        build_live_usage_snapshot,
        build_non_technical_onboarding_guide,
        discover_cloud_provider_models,
        discover_local_runtime_models,
        format_provider_discovery_line,
        list_model_slots_by_capability,
        resolve_model_slot_profile,
        run_guided_setup,
        run_runtime_doctor,
        verify_guided_model_onboarding,
        verify_guided_secret_onboarding,
    )
    from adapters.pipeline import (  # noqa: F401
        PipelineRequest,
        format_pipeline_summary,
        run_e2e_pipeline,
        select_pipeline_route,
    )
    from adapters.quota import (  # noqa: F401
        DEFAULT_QUOTA_STATE_PATH,
        AimdPolicy,
        QuotaGovernor,
        QuotaObservationHook,
        TelemetryAdmissionController,
        attach_quota_status,
        clear_policy_cache,
        clear_quota_observation_hooks,
        format_quota_governor_lines,
        latest_quota_observation,
        load_active_aimd_policy,
        quota_status_snapshot,
        record_exchange_tokens,
        register_quota_observation_hook,
        reset_shared_governor,
        resolve_quota_state_path,
        run_governed_http,
        shared_governor,
    )
    from adapters.sandbox import (  # noqa: F401
        DEFAULT_ALLOWED_ENV_KEYS,
        DEFAULT_MAX_OUTPUT_BYTES,
        DEFAULT_MAX_TIMEOUT_SECONDS,
        DEFAULT_SANDBOX_TOOL_ID,
        DEFAULT_TIMEOUT_SECONDS,
        DEFAULT_TOOLS_CATALOG_PATH,
        SHELL_METACHARACTERS,
        SandboxPolicy,
        SandboxProcessResult,
        SandboxProcessRunner,
        SandboxValidationResult,
        build_sandbox_policy_from_catalog,
        build_scrubbed_env,
        dispatch_catalog_tool,
        resolve_confined_path,
        run_sandboxed_command,
        scan_untrusted_output,
        validate_sandbox_command,
        wrap_untrusted_output,
    )
    from adapters.secrets import (  # noqa: F401
        DEFAULT_BITWARDEN_ITEM_PREFIX,
        DEFAULT_BITWARDEN_TIMEOUT_SECONDS,
        DEFAULT_KEYRING_SERVICE_PREFIX,
        BitwardenCommandResult,
        BitwardenCommandRunner,
        BitwardenSecretResolver,
        KeyringGetter,
        OsKeyringSecretResolver,
        build_default_secret_resolver_registry,
        list_secret_backend_options,
    )
    from adapters.transport import (  # noqa: F401
        ALLOWED_HTTP_SCHEMES,
        DEFAULT_API_PATH,
        DEFAULT_AUTH_HEADER,
        DEFAULT_AUTH_SCHEME,
        DEFAULT_HEALTH_PATH,
        DEFAULT_HEALTH_PATHS,
        DEFAULT_USER_AGENT,
        OPENAI_COMPATIBLE_ADAPTER_TYPES,
        PROBE_FALLBACK_STATUS_CODES,
        GenericCatalogModelAdapter,
        HttpProbeCallable,
        HttpTransportCallable,
        HttpTransportResponse,
        classify_http_status_error,
        is_valid_http_endpoint,
        merge_http_headers,
        resolve_probe_paths,
        urllib_http_get_probe,
        urllib_http_transport,
    )

_LAZY_MODULE_EXPORTS: dict[str, str] = {
    "adapters.cli": "build_unified_cli_parser run_unified_cli",
    "adapters.contracts": (
        "DEFAULT_ENV_SECRET_PREFIX DEFAULT_MODEL_CAPABILITIES_CATALOG_PATH "
        "DEFAULT_ONBOARDING_PROFILES_CATALOG_PATH REDACTED_SECRET_PLACEHOLDER "
        "SECRET_REF_PATTERN SECRET_REF_SCHEME AdapterTransportError EnvSecretResolver "
        "ModelAdapter ModelInvocationRequest ModelInvocationResponse ParsedSecretRef "
        "SecretResolver SecretResolverRegistry SecretSetupCheckResult SecretValue "
        "TelemetryExporter TelemetryExportResult build_fallback_step_handler "
        "build_guided_secret_ref build_model_request_from_catalog build_roadblock_callback "
        "build_routed_step_handler build_step_handler_from_adapter build_telemetry_callback "
        "expand_catalog_fallback_chain is_valid_secret_ref load_model_capabilities_map "
        "load_onboarding_profiles_map parse_secret_ref validate_model_onboarding_bundle "
        "validate_secret_ref_setup"
    ),
    "adapters.dogfood": (
        "DEFAULT_MAX_CONTEXT_CHARS CheckerLoopRunner DrafterCallback FileSnapshot "
        "PatchApplyResult PatchOperation VerificationRunner WorkspaceSnapshot apply_patch_set "
        "build_dogfood_arg_parser build_dogfood_sandbox_policy collect_target_file_context "
        "draft_with_catalog_failover extract_failure_summary format_dogfood_summary "
        "normalize_patch_operations resolve_catalog_root resolve_dogfood_retry_cap "
        "rollback_workspace_snapshot "
        "run_dogfood_builder_loop run_dogfood_verification validate_patch_path"
    ),
    "adapters.eval_sweep": (
        "DEFAULT_EVAL_HARNESS_ID DEFAULT_MAX_CASES DEFAULT_MAX_CONCURRENCY "
        "DEFAULT_ROLES_CATALOG_PATH DEFAULT_SKILLS_CATALOG_PATH VALID_SWEEP_SCOPES "
        "build_eval_cases build_eval_sweep_arg_parser build_routing_feedback_snapshot "
        "derive_actionable_recommendations digest_trajectory_jsonl discover_sweep_slots "
        "format_actionable_scoreboard run_eval_sweep summarize_sweep_results "
        "write_routing_feedback_json"
    ),
    "adapters.pipeline": (
        "PipelineRequest format_pipeline_summary run_e2e_pipeline select_pipeline_route"
    ),
    "adapters.quota": (
        "AimdPolicy DEFAULT_QUOTA_STATE_PATH QuotaGovernor QuotaObservationHook "
        "TelemetryAdmissionController attach_quota_status clear_policy_cache "
        "clear_quota_observation_hooks format_quota_governor_lines latest_quota_observation "
        "load_active_aimd_policy quota_status_snapshot record_exchange_tokens "
        "register_quota_observation_hook reset_shared_governor resolve_quota_state_path "
        "run_governed_http shared_governor"
    ),
    "adapters.ingest": (
        "DEFAULT_NEAR_DUPLICATE_THRESHOLD DEFAULT_SIMILARITY_WARNING_THRESHOLD "
        "PLANNED_SHARD_FILENAME SUPPORTED_INGEST_ENTITIES EntityCatalogSpec "
        "build_ingest_arg_parser check_candidate_duplicates compute_entry_similarity "
        "format_ingest_summary ingest_candidate_batch load_candidate_batch "
        "sanitize_candidate_entry"
    ),
    "adapters.model_check": (
        "AUDIT_VERDICT_CHECKER_PROMPT AUDIT_VERDICT_SCHEMA_PATH "
        "AUDIT_VERDICT_SYSTEM_INSTRUCTION DEFAULT_HARNESSES_CATALOG_PATH "
        "DEFAULT_MODELS_CATALOG_PATH DEFAULT_ROLE_SYSTEM_INSTRUCTIONS "
        "DEFAULT_ROUTERS_CATALOG_PATH DEFAULT_ROUTING_FEEDBACK_PATH "
        "DEFAULT_SECRETS_CATALOG_PATH "
        "append_trajectory_jsonl build_metrics_rollup "
        "classify_audit_verdict classify_checker_agreement evaluate_drafter_checker_gates "
        "format_doctor_summary format_model_check_summary load_audit_verdict_schema "
        "load_routing_feedback looks_like_audit_verdict rank_candidates_with_feedback "
        "resolve_drafter_and_checker_slots run_drafter_and_checker "
        "run_drafter_checker_gate_loop run_model_check validate_audit_verdict"
    ),
    "adapters.onboarding": (
        "assess_ollama_readiness build_end_user_setup_walkthrough "
        "build_live_execution_handler build_live_usage_snapshot "
        "build_non_technical_onboarding_guide discover_cloud_provider_models "
        "discover_local_runtime_models format_provider_discovery_line "
        "list_model_slots_by_capability resolve_model_slot_profile run_guided_setup "
        "run_runtime_doctor verify_guided_model_onboarding verify_guided_secret_onboarding"
    ),
    "adapters.sandbox": (
        "DEFAULT_ALLOWED_ENV_KEYS DEFAULT_MAX_OUTPUT_BYTES DEFAULT_MAX_TIMEOUT_SECONDS "
        "DEFAULT_SANDBOX_TOOL_ID DEFAULT_TIMEOUT_SECONDS DEFAULT_TOOLS_CATALOG_PATH "
        "SHELL_METACHARACTERS SandboxPolicy SandboxProcessResult SandboxProcessRunner "
        "SandboxValidationResult build_sandbox_policy_from_catalog build_scrubbed_env "
        "dispatch_catalog_tool resolve_confined_path run_sandboxed_command scan_untrusted_output "
        "validate_sandbox_command wrap_untrusted_output"
    ),
    "adapters.secrets": (
        "DEFAULT_BITWARDEN_ITEM_PREFIX DEFAULT_BITWARDEN_TIMEOUT_SECONDS "
        "DEFAULT_KEYRING_SERVICE_PREFIX BitwardenCommandResult BitwardenCommandRunner "
        "BitwardenSecretResolver KeyringGetter OsKeyringSecretResolver "
        "build_default_secret_resolver_registry list_secret_backend_options"
    ),
    "adapters.transport": (
        "ALLOWED_HTTP_SCHEMES DEFAULT_API_PATH DEFAULT_AUTH_HEADER DEFAULT_AUTH_SCHEME "
        "DEFAULT_HEALTH_PATH DEFAULT_HEALTH_PATHS DEFAULT_USER_AGENT "
        "OPENAI_COMPATIBLE_ADAPTER_TYPES PROBE_FALLBACK_STATUS_CODES "
        "GenericCatalogModelAdapter HttpProbeCallable HttpTransportCallable "
        "HttpTransportResponse classify_http_status_error is_valid_http_endpoint "
        "merge_http_headers resolve_probe_paths urllib_http_get_probe urllib_http_transport"
    ),
}

_EXPORT_TO_MODULE: dict[str, str] = {
    symbol: module_name
    for module_name, symbols in _LAZY_MODULE_EXPORTS.items()
    for symbol in symbols.split()
}

__all__: list[str] = sorted(_EXPORT_TO_MODULE)  # noqa: PLE0605


def __getattr__(name: str) -> Any:
    """Resolve and cache exported adapter symbols lazily on first access."""
    module_name = _EXPORT_TO_MODULE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Return sorted module attributes including all lazy public re-exports."""
    return sorted({*globals(), *__all__})
