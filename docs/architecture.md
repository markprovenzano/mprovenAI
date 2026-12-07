# mprovenAI Architecture

Authoritative architecture overview for mprovenAI. Upon Milestone 4 completion, `PLAN.md` retires to a concise pointer while this document, `docs/adr/`, `GLOSSARY.md`, `catalogs/`, and GitHub Issues serve as the enduring source of truth for human end-users, contributors, and AI development harnesses alike.

## System Invariants

- Every layer (deterministic checks, models, and humans) is assumed fallible; the architecture actively surfaces disagreement for review.
- Full statelessness across invocations — each call driven solely from a minimal **Ledger** projection and relying exclusively on its projected slice — is the core execution target; the **Ledger** on disk (`ledger/current.json`, shaped by `catalogs/schemas/ledger.json`) is the sole durable state.
- One **Harness** invocation produces one primary output matching a validated schema; additional required actions route to distinct downstream harnesses.
- **Deterministic gates** execute ahead of any model call and ahead of any state commit.
- Language in prompts, skills, catalogs, and documentation uses positive framing; negative constraints live exclusively in **Deterministic gates**.
- The core system stays multi-user and model-agnostic: per-user preferences and credentials live in isolated **User configuration** and external secret stores, and model or router identifiers appear solely as selectable catalog entries.
- Selectable model entries in `catalogs/models.json` validate strictly against `catalogs/schemas/models.json` across both `"planned"` and `"active"` statuses, keeping model and router selection declarative in catalogs and user configuration.

## Repository & Layered Package Layout (`src/mprovenAI/`)

Core Python source lives in a standard, installable `src/` layout configured via `pyproject.toml`:

- `src/mprovenAI/harness/`: **Harness** loop (`harness.py`), runtime catalog gate, approval, resilience, roadblock persistence, and trajectory evaluator (`runtime_policy.py`), catalog-driven model/handler router with quota degradation and **Shadow evaluation** (`routing.py`), **Deterministic gates** (`gates.py`, `code_checks.py`, `catalog_hygiene.py`, `run_gates.py`), strict JSON Schema validator (`validate.py`), catalog-driven skill resolver and **Check selection policy** evaluator (`skills.py`), guided onboarding preset renderer and validator (`onboarding.py`), **README reflection loop** (`reflect_readme.py`), and built-in deterministic handlers (`handlers/init.py`).
- `src/mprovenAI/projection/`: pure **Context projection** (`project.py`) accepting skill metadata (`skill_names`, `skill_loader`), caller-supplied **Projection profile** configs from `catalogs/input_formats.json` (`input_format`), bounded `retry_context`, and text `redactor` callables solely through explicit interfaces with zero imports from `mprovenAI.harness`, `skills`, `adapters`, relative boundary escapes, or I/O and network stdlib modules.
- `catalogs/` & `catalogs/schemas/`: single source of truth for all active and `"planned"` capabilities — including all narrow **Core skills** and scoped step/governance **Skills** in `catalogs/skills.json` (with the legacy `skills/` directory retired) and the authoritative **Catalog registry** inside `catalogs/meta.json` — plus centralized Draft 2020-12 JSON schemas (including `catalogs/schemas/ledger.json`, `catalogs/schemas/step_decision.json`, `catalogs/schemas/compact_ledger_delta.json`, `catalogs/schemas/rl_trajectory_record.json`, `catalogs/schemas/goal_context.json`, `catalogs/schemas/usage_snapshot.json`, `catalogs/schemas/roadblock_record.json`, `catalogs/schemas/gate_ratchet_record.json`, `catalogs/schemas/catalog_onboarding.json`, and `catalogs/schemas/catalog_entry_onboarding.json`) tagged with **Schema maturity** (`"stable"` or `"provisional"`).
- `docs/` & `docs/adr/`: enduring architecture specification and numbered **ADR** files (including candidate `0003-adapters-boundary-and-secret-resolution.md` awaiting **ADR human gate** approval).
- `tests/`: deterministic unit, replay, schema, boundary, secret-isolation, transport-adapter, and adaptive-loop verification suite.
- `adapters/`: isolated **Adapter boundary** package outside `src/mprovenAI/` containing vendor-agnostic stdlib-only protocols (`adapters/contracts.py`: `ModelAdapter`, `SecretResolver`, `EnvSecretResolver`, `SecretResolverRegistry` for multi-backend catalog dispatch across `catalogs/secrets.json`, `TelemetryExporter`, redacting `SecretValue` containers, opaque `secret://` **Secret reference** parsing, **Guided secret setup** validators `build_guided_secret_ref`, `validate_secret_ref_setup`, and `validate_model_onboarding_bundle` supporting user `endpoint_url_overrides` and `upstream_model_overrides`, structured `AdapterTransportError`, fixed catalog fallback-chain builder `build_fallback_step_handler`, and routing-bound multi-tier handler builder `build_routed_step_handler`), multi-backend edge secret resolvers (`adapters/secrets.py`: `BitwardenSecretResolver`, `OsKeyringSecretResolver`, `list_secret_backend_options`, and `build_default_secret_resolver_registry` governed declaratively by `catalogs/secrets.json`), isolated plain-English guided onboarding, explicit Ollama readiness prompting, edge composition, and redacted dry-run verification helpers (`adapters/onboarding.py`: `assess_ollama_readiness`, `build_end_user_setup_walkthrough`, `build_non_technical_onboarding_guide`, `verify_guided_secret_onboarding`, `verify_guided_model_onboarding`, `build_live_execution_handler`), plus the **Generic transport adapter** (`adapters/transport.py`: `GenericCatalogModelAdapter` with `for_catalog_models`, `check_slot_onboarding_readiness`, and opt-in `probe_endpoint_reachability` / `urllib_http_get_probe`, plus `classify_http_status_error` driven strictly by `catalogs/models.json` request parameters with zero hardcoded model names), strictly isolated from core imports and enforced by the active **Module boundary check**.

## Dynamic Adaptive Harness Loop & RL Readiness

`src/mprovenAI/harness/harness.py` dynamically resolves the active profile from `catalogs/harnesses.json` (`load_harnesses_catalog`, `resolve_harness_profile`) and the active loop definition from the **Loop topology catalog** (`catalogs/loop_topologies.json`, `load_loop_topologies_catalog`, `resolve_loop_topology`), adapting execution stages and iteration bounds to the active goal (`build_execution_sequence`, `resolve_effective_max_iterations`). The classic 6-step harness loop (`deterministic_six_step`) is one selectable catalog entry alongside read-only, telemetry-instrumented, human-gated, adversarial, crawling-audit, and council topologies. Missing or malformed catalog configurations fail closed with a structured `blocked` outcome while preserving the disk **Ledger** intact.

### Registered Execution Stages

Profiles compose ordered sequences from ten registered stages:

1. `load_state` (core): reconstruct active state solely from the local **Ledger** file (`load_state`).
2. `project_context` (core): resolve and validate step **Skill** contracts dynamically via `catalogs/skills.json` through `src/mprovenAI/harness/skills.py`, select the active **Projection profile** from `catalogs/input_formats.json`, build a fresh whitelisted slice and deterministic prompt via pure **Context projection** (`src/mprovenAI/projection/project.py`), and evaluate catalog-driven routing and optional **Shadow evaluation** (`src/mprovenAI/harness/routing.py`) against `catalogs/models.json`, `catalogs/routers.json`, **Goal context**, and **Usage snapshot**.
3. `pre_call_gates` (core): run locked zero-token **Deterministic gates** (including the active **Runtime secret redaction gate**) plus active `pre_call` rules loaded dynamically from `catalogs/gates.json` (filtered by `applies_to_harnesses` and `gate_type`) and applicable **Failure catalog** safeguards from `catalogs/failures.json`, verifying projected payload keys and rendered context satisfy history-isolation, positive-framing, stateless-drift, secret/PII redaction, and catalog rules.
4. `invoke_handler` (core): pass only the projected slice (plus deterministic retry error context on bounded retries) to an injectable `StepHandler` callable (defaulting to the deterministic stub `src/mprovenAI/harness/handlers/init.py`, or composed at the edge from `adapters/contracts.py` `build_fallback_step_handler` / `build_routed_step_handler` or `adapters/onboarding.py` `build_live_execution_handler` binding per-step catalog routing decisions via duck-typed `bind_routing_decision` and walking `fallback_chain` entries). Transport, offline, timeout, and quota exceptions are caught cleanly, classified against `catalogs/failures.json`, retried within `catalogs/resilience.json` bounds, and surfaced with redacted roadblock/trajectory records and plain-English `user_guidance` while keeping the disk **Ledger** intact.
5. `adversarial_review` (optional expansion): run an adversarial challenge check (`adversarial_reviewer` callback or baseline check) under the disagreeable-harness pattern ahead of final validation, capturing a **Roadblock record** whenever disagreement surfaces.
6. `post_call_gates` (core): validate the candidate delta against `catalogs/schemas/step_decision.json` via `src/mprovenAI/harness/validate.py`, enforce the **Runtime secret redaction gate** so unredacted secrets and PII stay out of the disk **Ledger**, execute active `post_call` rules from `catalogs/gates.json` and **Failure catalog** safeguards from `catalogs/failures.json`, update `attempt_counts` durably, merge deduplicated bounded compact summaries into `ledger["roadblocks"]`, and validate the resulting **Ledger** snapshot against `catalogs/schemas/ledger.json`.
7. `gate_ratchet_review` (optional expansion): evaluate a gap-crossing review record via `evaluate_gate_ratchet` to decide whether a model-resolved rule promotes into a zero-token **Deterministic gate**.
8. `human_approval_gate` (optional expansion): require explicit approval via `approval_callback` whenever catalog-driven **Approval policy** evaluation (`mode`, `trigger_conditions`, `require_human_approval`, and `complexity`) activates confirmation ahead of committing.
9. `commit_state` (contractible): write the updated **Ledger** atomically via temporary file replacement so mid-step interruptions preserve the last committed state for clean replay.
10. `emit_telemetry` (optional expansion): emit a compact, redacted, schema-valid **RL trajectory record** (`catalogs/schemas/rl_trajectory_record.json`, verified against `catalogs/telemetry.json` `redact_pii` settings via `verify_telemetry_redaction`) across passing (`committed`, `reviewed`) and `blocked` outcomes using catalog gate, failure, and resilience penalty weights.

### Goal-Driven Expansion, Contraction, Resilience & Roadblock Loop

Each harness profile declares an **Adaptive loop policy** (`adaptive_loop_policy`), a catalog-driven **Approval policy** (`approval_policy` with modes `none`, `on_mutation`, `on_high_stakes`, or `always`, declarative `trigger_conditions`, and `approver_role` evaluated purely from catalog data with zero hardcoded harness-name branches), a default resilience policy in `catalogs/resilience.json`, and an **RL tuning policy** (`rl_tuning`):

- Fail-closed loop bounds: omitting `adaptive_loop_policy` disables stage expansion, stage contraction, and iteration scaling by default; `resolve_effective_max_iterations` scales iteration ceilings strictly when `allow_iteration_scaling` is `true` within `[min_iterations, max_iterations_cap]`.
- Stage expansion: complex or `high_stakes` goals (or explicit flags `require_adversarial_review`, `require_gate_ratchet`, `record_trajectory`) dynamically insert permitted optional stages in canonical invariant-preserving order; **Approval policy** evaluation declaratively inserts `human_approval_gate` whenever `mode`, `trigger_conditions`, `complexity`, or `require_human_approval` match.
- Stage contraction: `minimal` or `read_only` goals dynamically drop permitted contractible stages (such as `commit_state` for read-only reviews or optional telemetry/review stages) while keeping locked core stages and active approval gates intact.
- Durable progression & bounded resilience retries: `run_loop` follows validated `delta["next_step"]` transitions, updates `attempt_counts` durably on every committed microstep, and runs bounded retries across `invoke_handler`, `post_call_gates`, and `adversarial_review` governed by `catalogs/resilience.json` (including active `model_fallback_escalation` for `model_unavailable`, `provider_timeout`, and `rate_limit_exceeded`, with `max_retries`, `retry_triggers`, `backoff_strategy`, selectable **Retry pacing mode** `pacing_mode` supporting non-blocking `schedule_only` default or injectable `sleep_fn` in `sleep_enabled` mode, selectable **Usage update policy** `usage_update_policy` with `none`, `in_memory_retry`, or `propagate_to_caller` cooldown/health updates, `inject_error_trace`, `expand_context_on_retry`, and `circuit_breaker_threshold`), halting cleanly with plain-English `user_guidance` when circuit breakers trip or every fallback slot is offline or quota-exhausted.
- Automated roadblock capture & selectable persistence: whenever gates block, offline/quota-exhausted model paths fail (`require_model_slot` or exhausted `fallback_chain`), adversarial review surfaces disagreement, human approval declines, or a resilience circuit breaker trips, the **Harness** builds a redacted, schema-valid **Roadblock record** (`catalogs/schemas/roadblock_record.json`, including provisional `attempt_count`, `attempted_models`, `pacing_mode`, `usage_update_mode`, and `total_tokens`), invokes any supplied `roadblock_callback`, attaches plain-English `user_guidance`, and persists outcomes according to the catalog-selected **Roadblock persistence policy** (`ledger_embedded`, `companion_jsonl`, `dual_ledger_and_jsonl`, or `callback_only` in `catalogs/harnesses.json`, paired with `roadblock_jsonl_queue` in `catalogs/memory.json`) while keeping the disk **Ledger** intact on blocked steps.
- Catalog-driven routing, multi-tier delegation & shadow evaluation: `src/mprovenAI/harness/routing.py` scores candidate slots from `catalogs/models.json` and `catalogs/routers.json` over capabilities, `context_tier`, `privacy_tier`, declarative **Multi-tier delegation** rules (`when_delegation_tier`, `target_delegation_tiers`, `delegation_policy.tier_fallback_order`, and `delegation_policy.prefer_local_for_tiers`), latency/cost bounds, per-slot usage health/cooldowns (optionally refreshed across retries and loops via `apply_usage_snapshot_update` honoring `Retry-After` headers and policy-controlled cooldown windows), acyclic `fallback_chain` traversal (exposing ordered `fallback_chain_candidates`, `selected_delegation_tier`, `availability_status`, and plain-English `user_guidance` when all slots are offline or quota-exhausted), and `quota_degradation_policy` with zero hardcoded model or router identifiers in Python, emitting counterfactual **Shadow evaluation** propensity scores plus comparative token, delegation-tier, attempt, pacing, and usage-update metrics inside `rl_trajectory_record` alongside active `input_format_id` and `roadblock_persistence_mode` selections.
- Locked safety invariants: `_check_ordering_constraints` guarantees that `load_state -> project_context -> pre_call_gates -> invoke_handler -> post_call_gates` remain locked and ordered ahead of any commit; future hardened ML/RL policy loops (`shadow_eval`, `offline_bandit`, `online_constrained_rl`) tune only within catalog-declared bounds using deterministic catalog-weighted scalar reward trajectories (`compute_step_reward`).

### Harness Profiles

- **Dev harness** (`dev`, active default): adaptive local workspace loop supporting expansion and contraction across development tasks.
- **Prod harness** (`prod`, planned): isolated compute loop with mandatory `human_approval_gate` and zero contraction of safety stages.
- Review harness (`ci_review`, planned): read-only GitHub review loop omitting `commit_state`.
- Crawling harness (`crawling_review`, planned): read-only **Crawling review** loop scanning catalogs, gates, and Ledger history for drift.
- Council harness (`council_review`, planned): high-stakes multi-model **Council** review loop combining `adversarial_review`, `gate_ratchet_review`, and `human_approval_gate`.

## Stateless Agents, Core Skills & Disk Ledger

- `catalogs/skills.json` is the sole single source of truth for **Skills** (both `skills/core/` and the legacy `skills/` directory are retired): four lean universal **Core skills** (`compact-handoff`, `one-primary-output`, `positive-framing`, `scope-to-projected-slice`) apply across every microstep, while step, governance, onboarding, verification, and review **Skills** (`init-microstep`, `glossary-compliance`, `source-of-truth-alignment`, `surface-disagreement`, `catalog-entry-onboarding`, `guided-secret-setup`, `scoped-verification-checks` carrying a declarative **Check selection policy**, plus planned audit/ratchet/adversarial contracts) live inline in `catalogs/skills.json` and activate selectively by `steps` and `applies_to_harnesses` so tiny microstep runs stay focused. Root `AGENTS.md` references `catalogs/skills.json` directly.
- The **Ledger** on disk (`ledger/current.json`, gitignored runtime artifact) records `phase`, `open_questions`, `artifacts`, `attempt_counts`, and `audit_log` conforming to `catalogs/schemas/ledger.json`, while companion JSONL roadblock queues (`ledger/*.jsonl`, gitignored runtime logs) capture detailed redacted **Roadblock record** lines whenever `companion_jsonl` or `dual_ledger_and_jsonl` mode is active.
- Only the **Harness** commits to the **Ledger** after `post_call_gates` (and any configured `human_approval_gate`) pass; blocked deltas preserve the committed **Ledger** intact.
- The **README reflection loop** (`src/mprovenAI/harness/reflect_readme.py`) runs outside the main harness loop, reading `catalogs/file_relationships.json` to refresh the marker-delimited live catalog status block inside `README.md` while preserving the developer guide.

## Deterministic Gates, Local Hooks & CI

Zero-token checks verify code, schemas, catalogs, skills, security, and workflows ahead of commit and merge:

- Shared catalog-driven gate runner: `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates` loads every `"active"` entry from `catalogs/gates.json` and `catalogs/failures.json`, supporting `regex_exclusion`, `schema_validation`, `python_check`, `cli_tool`, and `ci_policy` gate types, plus optional `--changed-files`, `--harness`, `--profile`, `--force-full`, and `--plan-only` flags driven dynamically by the **Check selection policy** in `catalogs/skills.json` (`select_verification_checks`) while preserving full active gate execution by default.
- Active quality, security, and governance gates include: `negative_framing_detector`, `stateful_drift_detector`, `structural_validator`, `handoff_presence_gate`, `anti_hardcoding_gate`, `domain_term_check`, `conversation_history_check`, `projected_prompt_history_check`, `source_of_truth_drift_check`, `same_commit_source_of_truth_check`, `pr_metadata_check`, `handoff_check`, `skill_contracts_check`, `catalog_integrity_check`, `failure_mode_safeguard_check`, `output_format_selection_check`, `multi_user_agnostic_check`, `agnostic_tooling_check`, `disagreeable_harness_check`, `disagreeable_crawl_check`, `multi_source_pipeline_check`, `gate_ratchet_check`, `ci_workflow_guardrail_check`, `secret_scan` (deterministic local scanner covering cloud, repository, LLM provider API keys, bearer tokens, and private keys + Gitleaks), `runtime_secret_redaction_gate` (active **Runtime secret redaction gate** guarding projected prompts, step decisions, roadblocks, and telemetry against unredacted secrets and PII), `model_activation_gate` (active **Model activation gate** validating adapter readiness, acyclic `fallback_chain`, `secret://` **Secret reference** targets, `privacy_tier`, and redaction readiness with zero empty-model or zero-active enforcement), `harness_topology_parity_check` (active **Harness topology parity check** confirming `catalogs/harnesses.json` omits retired inline `execution_stages` and resolves loop sequences solely through `catalogs/loop_topologies.json`), `catalog_onboarding_and_retention_gate` (active **Catalog onboarding and retention gate** validating **Catalog registry** completeness, deterministic **Catalog onboarding record** and **Catalog entry onboarding record** contracts, **Catalog retention class** protection for core and foundational catalogs, and split/curation metadata for oversized catalogs), `roadmap_archiving_gate` (active **Roadmap archiving gate** verifying completed slices reside solely in `catalogs/roadmap_completed.json` with zero duplicate slice IDs across active and completed stores, resolved dependencies, strict Draft 2020-12 schema compliance, and recorded completed milestone provenance), `lockfile_check` (`pyproject.toml` + stdlib/declared dependency verification), `complexity_cap` (AST McCabe `<= 10` across `src/mprovenAI/` and `adapters/`), `module_boundary_check` (AST layered boundary check resolving absolute and relative imports plus I/O and network stdlib isolation in `projection/` and strict **Adapter boundary** isolation), `static_security_scan` (AST unsafe call scanner across `src/mprovenAI/` and `adapters/`), `build_and_artifact_verification` (`compileall` across `src`, `adapters`, and `tests`), `adr_presence_check`, `dev_preflight_check` (non-blocking local `.venv`, `pre-commit`, and `PYTHONUTF8`/`PYTHONPATH` advisory check), `unit_and_integration_test_suite`, `test_coverage_threshold` (`coverage --fail-under=80`), and `codecov_coverage_upload`.
- CI workflow (`.github/workflows/gates.yml`) stays a thin runner executing `gitleaks/gitleaks-action@v2`, `python -m mprovenAI.harness.run_gates`, `coverage run -m unittest discover -s tests -v` (`--fail-under=80`), and `codecov/codecov-action@v5`, while `ci_workflow_guardrail_check` guards against duplicating business-logic checks inside YAML.
- Local hooks (`.pre-commit-config.yaml`) run `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, and the full `deterministic-gates` suite on every commit.
- Gate rollout rule: every new gate starts scoped to verified targets, existing source-of-truth files pass ahead of CI enforcement, and any exception records an exact target identifier and rationale in the same change.

## Catalogs as Data

Every selectable capability and planned enterprise guardrail lives as strict Draft 2020-12 schema-validated JSON under `catalogs/` (with matching schemas in `catalogs/schemas/` verified by `catalog_integrity_check`):

- `catalogs/gates.json` (**Gates catalog**): active and planned **Deterministic gates** with `execution_phase`, `tool_id`, `rl_penalty_weight`, and `required_workflow_markers`.
- `catalogs/tools.json` (**Tools catalog**): active and planned open-source tools across linting, typing, dead-code, dependencies, secret scanning, coverage, evaluation, tracing, routing, identity, sandboxing, queues, and PII redaction.
- `catalogs/harnesses.json` (**Harnesses catalog**): `dev`, `prod`, `ci_review`, `crawling_review`, and `council_review` profiles requiring `default_loop_topology_id` into `catalogs/loop_topologies.json` (with redundant inline `execution_stages` retired and enforced by `harness_topology_parity_check`), alongside `adaptive_loop_policy`, catalog-driven `approval_policy`, selectable `default_input_format_id`, selectable **Roadblock persistence policy** (`roadblock_persistence_policy`), `system_mutation_allowed`, `tenant_isolation_mode`, `allowed_privacy_tiers`, `max_cost_usd_per_run`, and `rl_tuning`.
- `catalogs/loop_topologies.json` (**Loop topology catalog**): selectable microstep loop definitions (`deterministic_six_step`, `read_only_five_step_review`, `telemetry_seven_step`, `human_gated_seven_step`, `adversarial_eight_step`, `crawling_audit_seven_step`, `council_nine_step_arbitration`) specifying `execution_stages`, `control_plane_mode`, `commits_state`, `adaptive_defaults`, `recommended_for_complexities`, and `rl_prior_weight`, validated strictly by `catalogs/schemas/loop_topologies.json`.
- `catalogs/models.json` (**Models catalog**): selectable provider-agnostic local and cloud slots (`local_gpu_default`, `local_cpu_fast`, `local_vllm_high_throughput`, `local_openai_compatible_workstation`, `coordination_routed_default`, `cloud_reasoning_high_stakes`, `cloud_long_context_synthesis`, `cloud_fast_routine_routed`) carrying `adapter_type`, `endpoint_url`, `upstream_model`, `api_path`, `auth_header`, `auth_scheme`, `context_tier`, `max_input_tokens`, `privacy_tier`, `rl_prior_weight`, `delegation_tier` (supporting **Multi-tier delegation**), `onboarding_profile`, provisional `capabilities`, `quota_policy`, `eval_priors`, `allowed_harness_types`, and `secret_ref`, validated strictly by `catalogs/schemas/models.json`.
- `catalogs/routers.json` (**Routers catalog**): active `deterministic_rule_router` plus planned `litellm`, `langgraph`, `crewai`, `council_reducer`, and `contextual_bandit_router` carrying provisional `context_tier_bounds`, `selection_rules` (with `when_delegation_tier` and `target_delegation_tiers`), `delegation_policy` (`enforce_strict_tier`, `tier_fallback_order`, `prefer_local_for_tiers`), `scoring_weights`, `quota_degradation_policy`, and shadow-eval `rl_policy` bounds.
- `catalogs/resilience.json` (**Resilience catalog**): active `deterministic_gate_block` and `model_fallback_escalation` (covering offline, timeout, and quota-exhausted model slots with selectable **Retry pacing mode** `pacing_mode` and **Usage update policy** `usage_update_policy`) plus planned schema-retry, loop-halt, adversarial-escalation, and idempotent-checkpoint policies.
- `catalogs/failures.json` (**Failure catalog**): active and planned failure rules (including active `model_unavailable`, `provider_timeout`, and `rate_limit_exceeded`) linked to resilience policies and RL penalties.
- `catalogs/skills.json` (**Skills catalog**): sole single source of truth for inline narrow **Core skills** and harness/step-scoped step, governance, onboarding, verification, and review **Skills** (`output_contract`, `output_schema`, declarative **Check selection policy** on `scoped-verification-checks`, context budgets, and RL priority weights) with the legacy `skills/` directory retired.
- `catalogs/onboarding_presets.json` (**Onboarding presets catalog**): strict Draft 2020-12 catalog (`catalogs/schemas/onboarding_presets.json`, protected under `long_term_foundation` in `catalogs/meta.json`) providing plain-English guided presets (`local_ollama_model`, `local_openai_compatible_model`, `cloud_routed_model`, `scoped_inline_skill`, `reusable_cli_or_mcp_tool`, `guided_secret_reference`) rendered and validated safely by `src/mprovenAI/harness/onboarding.py` and `adapters/onboarding.py` while keeping raw secrets strictly outside Git, catalogs, and logs.
- `catalogs/output_formats.json` (**Output formats catalog**): hard-bound `state_of_union_card` and `compact_ledger_delta` plus planned `step_decision_card` and `rl_trajectory_record` (`catalogs/schemas/rl_trajectory_record.json`).
- `catalogs/input_formats.json` (**Input formats catalog**): active selectable **Projection profile** entries (`compact_phase_slice`, `minimal_ledger_slice`, `expanded_retry_slice`) plus planned `audit_review_slice`, declaring `allowed_ledger_fields`, `include_retry_context`, `max_list_items`, `max_context_tokens`, `truncation_policy`, and `rl_prior_weight`.
- `catalogs/memory.json` (**Memory catalog**): active `disk_ledger_default` and `roadblock_jsonl_queue` plus planned `postgres_checkpoint_store`, `redis_ephemeral_cache`, and `user_isolated_vector_store`.
- `catalogs/telemetry.json` (**Telemetry catalog**): active `local_stdout_minimal` plus planned `otel_langfuse_prod` and `otel_phoenix_eval`.
- `catalogs/roles.json` (**Roles catalog**): active `microstep_executor` plus planned `adversarial_reviewer`, `gate_ratchet_auditor`, and `crawling_auditor`.
- `catalogs/principles.json` (**Principles catalog**): twelve active enduring system principles linked to enforcing gates.
- `catalogs/secrets.json` (**Secrets catalog**): abstract secret-store adapters (`bitwarden` preferred at `preference_rank: 1`, `os_keyring` and `local_env` fast paths at ranks 2–3, plus enterprise `openbao` and `infisical` at ranks 4–5) carrying declarative `preference_rank`, `recommended_tier`, `recommended_use_case`, and `onboarding_guidance` for **Guided secret setup** while keeping actual secrets strictly outside public repositories.
- `catalogs/roadmap.json` (**Roadmap catalog**): lean, forward-looking active (`in_progress`), `planned`, and `deferred` milestone slice plan driven by a declarative **Roadmap prioritization policy** (`prioritization_policy` and per-slice `priority_signals` ranked dynamically by `score_roadmap_slice`, `rank_roadmap_slices`, and `select_next_roadmap_slice` in `runtime_policy.py` and `catalog_hygiene.py`), currently prioritizing Slice 5.8.5 (`in_progress`, non-technical setup walkthrough, explicit Ollama readiness prompting, and multi-backend Bitwarden/OS-keyring/env secret resolvers) and Slice 5.9 (claim-vs.-execution and hallucination verification) ahead of deferred Slice 5.10 (normalized catalog storage evaluation across SQLite, PostgreSQL, and DuckDB).
- `catalogs/roadmap_completed.json` (**Completed roadmap catalog**): strict Draft 2020-12 historical archive (validated by `catalogs/schemas/roadmap_completed.json` and protected under `long_term_foundation` in `catalogs/meta.json`) preserving completed Milestone 5 Slices 5.1–5.8.4 (including Slice 5.8 `#64`, Slice 5.8.1 `#65`, Slice 5.8.2 `#66`, Slice 5.8.3 `#67`, and Slice 5.8.4 `#68`) with merged pull request provenance, consulted alongside `catalogs/roadmap.json` by `evaluate_adr_revisit_triggers` and `select_next_roadmap_slice`, and enforced by `roadmap_archiving_gate`.
- `catalogs/adrs.json` (**ADRs catalog**): strict Draft 2020-12 catalog tracking every **ADR** under `docs/adr/`, its `document_status`, its `review_disposition` (supporting **Catalog-backed ADR** entries via dynamic `option_catalogs` using `option_resolution_mode` — `catalog_eligible`, `catalog_active`, `catalog_all`, or `explicit_list` — as well as **Deferred ADR** entries), `deferral_rationale`, and structured **Revisit trigger** rules evaluated dynamically against `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, metrics, and lifecycle events.
- `catalogs/templates.json` (**Templates catalog**), `catalogs/file_relationships.json` (**File-relationship catalog**), and `catalogs/meta.json` (**Catalog meta-description**): governs shared Draft 2020-12 catalog conventions, the authoritative **Catalog registry** covering every file under `catalogs/*.json` (including `roadmap_completed.json`), **Catalog retention class** durability tiers (`protected_core`, `long_term_foundation`, `curated_operational`, `ephemeral_staging`) protecting long-term core and foundational catalogs from automated retirement, entry onboarding requirements, and split/curation metadata for oversized catalogs (`tools.json`, `gates.json`), paired with `catalogs/schemas/catalog_onboarding.json` and `catalogs/schemas/catalog_entry_onboarding.json`.

## Architecture Decision Records

Decisions meeting all three **ADR trigger criteria** (hard-to-reverse impact across modules or workflows, surprising behavior or scope, and a real trade-off across alternatives) are drafted under `docs/adr/` (`NNNN-slug.md`) and indexed in `catalogs/adrs.json` (**ADRs catalog**). A **Harness** or **Agent** may draft candidate ADR text; acceptance requires explicit human approval under the **ADR human gate**. Rather than locking architectural dimensions to a single static choice or merely deferring them, **Catalog-backed ADR** entries record `review_disposition: "catalog_backed"` alongside dynamic `option_catalogs` (`option_resolution_mode: "catalog_eligible"` / `"catalog_active"` / `"catalog_all"` / `"explicit_list"`) linking each ADR topic to strict Draft 2020-12 catalogs (covering loop topologies, durable state/projection profiles, harness/routing/resilience policies, and secret/model/telemetry adapters) resolved dynamically via `list_adr_selectable_options` and `resolve_adr_option` so newly onboarded catalog entries become selectable without manual edits to `catalogs/adrs.json`. Automated validation of ADR files, option-catalog schemas, dynamic selectable/default option alignment, markdown references, and ADR-triggering change payloads runs actively via the **ADR presence check** (`adr_presence_check`), while `evaluate_adr_revisit_triggers` surfaces ADRs ready for human review.

## End-User Setup Walkthrough (Point A to Point B)

This plain-English walkthrough guides new and non-technical users from a fresh repository copy to a verified first microstep without assuming Ollama is installed or running and while keeping every credential strictly outside Git, catalogs, logs, and telemetry.

### Step 1: Prepare Your Local Python Environment

1. Create and populate the project-local virtual environment:
   - Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
   - macOS / Linux: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then export `PYTHONUTF8=1` and `PYTHONPATH=src`.
2. Confirm baseline workspace health with deterministic zero-token checks:
   - `python -m mprovenAI.harness.run_gates`

### Step 2: Check Ollama Availability Explicitly and Choose Local vs. Cloud Path

mprovenAI checks Ollama availability explicitly rather than assuming Ollama is installed or running. Call `adapters.assess_ollama_readiness(models_catalog, secrets_catalog=secrets_catalog)` (or `adapters.build_end_user_setup_walkthrough(...)`) to prompt interactively or run an opt-in reachability probe (`probe_endpoint=True`), then follow the matching path:

- **Path A — Local Ollama (Private, Zero API Keys)**:
  - Check whether Ollama is installed and running (`ollama list` or `ollama serve` at `http://localhost:11434/v1`).
  - Pull a model tag locally (for example `ollama pull qwen2.5:7b-instruct`) and supply your chosen tag via `upstream_model_overrides` on cataloged Ollama slots (`local_gpu_default`, `local_cpu_fast`).
  - Skip Step 3 when running strictly on local Ollama.
- **Path B — Alternate Local OpenAI-Compatible Server (Zero API Keys)**:
  - When Ollama is absent or offline and another local server is running (LM Studio, vLLM, or llama.cpp), point to its local URL via `local_openai_compatible_workstation` (`http://localhost:1234/v1`) or `local_vllm_high_throughput` (`http://localhost:8000/v1`) with your served `upstream_model` override.
- **Path C — Cloud or Routed Fallback Path (External Secret Store Only)**:
  - When running without local Ollama (or pairing local routine steps with high-stakes cloud reasoning via **Multi-tier delegation**), select a cataloged cloud slot (`cloud_fast_routine_routed`, `cloud_reasoning_high_stakes`, or `coordination_routed_default`), supply your HTTPS `endpoint_url_overrides` and `upstream_model_overrides` in isolated **User configuration**, and complete Step 3.

### Step 3: Set Up an External Secret Store (Catalog-Driven from `catalogs/secrets.json`)

Secret backend selection stays completely catalog-driven in `catalogs/secrets.json` (ordered by `preference_rank` and `recommended_tier`). Core Python code passes only opaque `secret://<adapter_id>/<scope>/<key_name>` **Secret reference** URIs while `adapters/secrets.py` resolves raw credentials strictly at the outbound transport edge behind `SecretValue`:

1. **Bitwarden (`bitwarden`, Preferred Vault — `preference_rank: 1`)**:
   - Install the Bitwarden CLI (`bw`), sign in (`bw login`), and unlock your vault (`bw unlock`) to export `BW_SESSION` in your local shell.
   - Save your provider API key as a Bitwarden item named `mprovenAI/<scope>/<key_name>` (password or secure note) strictly outside Git.
   - Reference it via `secret://bitwarden/<scope>/<key_name>` resolved by `adapters.BitwardenSecretResolver`.
2. **OS Keyring (`os_keyring`, Desktop Fast Path — `preference_rank: 2`)**:
   - For quick Point A to Point B desktop testing, install the optional `keyring` library (`pip install keyring`) and store your key in Windows Credential Manager, macOS Keychain, or Linux Secret Service: `python -m keyring set mprovenAI:<scope> <key_name>`.
   - Reference it via `secret://os_keyring/<scope>/<key_name>` resolved by `adapters.OsKeyringSecretResolver`.
3. **Ephemeral Shell Environment (`local_env`, Zero-Install Fast Path — `preference_rank: 3`)**:
   - For rapid Point A to Point B smoke testing or CI, export `MPROVENAI_SECRET_<SCOPE>_<KEY_NAME>` inside your current shell session strictly outside tracked repository files.
   - Reference it via `secret://local_env/<scope>/<key_name>` resolved by `adapters.EnvSecretResolver`.
4. **Enterprise Vaults (`openbao`, `infisical`, `planned`)**:
   - Available in `catalogs/secrets.json` for organization-scale leased credentials and automated rotation.

### Step 4: Verify Safely with Redacted Probes and Run a First Microstep

1. Run redacted secret verification via `adapters.verify_guided_secret_onboarding(..., probe_resolve=True)` — diagnostics report ready/resolved state and non-secret lookup hints (`bitwarden_item:...`, `os_keyring:...`, or `env:...`) with zero raw credentials.
2. Run slot readiness and opt-in reachability probing via `adapters.verify_guided_model_onboarding(..., probe_secret=True, probe_endpoint=True)`.
3. Compose `adapters.build_live_execution_handler(models_catalog, secrets_catalog=secrets_catalog, ...)` (which registers Bitwarden, OS keyring, and `local_env` resolvers automatically via `build_default_secret_resolver_registry`) and invoke `mprovenAI.harness.harness.run_step(...)` to verify deterministic pre/post-call gates, secret redaction, and atomic disk **Ledger** commits.

## Notebook-to-Catalog Candidate Staging Plan

Contributors can organize candidate `"planned"` skills, tools, and model slots outside the coding harness (for example in Gemini Desktop paired with Gemini Notebook during quota cooldowns) and bring clean, pre-sorted batches into `catalogs/` with minimal token overhead:

1. Keep raw API keys, personal tokens, emails, and passwords strictly outside notebooks; record only logical `secret://<adapter_id>/<scope>/<key_name>` components (`secret_adapter_id`, `secret_scope`, `secret_key_name`) pointing to an external backend in `catalogs/secrets.json`.
2. Phrase every candidate summary, description, and instruction affirmatively using positive framing so deterministic framing checks pass on the first validation run.
3. Structure each staged note as a compact JSON candidate list matching the active `preset_id` values in `catalogs/onboarding_presets.json` (`local_ollama_model`, `local_openai_compatible_model`, `cloud_routed_model`, `scoped_inline_skill`, `reusable_cli_or_mcp_tool`, `guided_secret_reference`):

```json
{
  "staging_version": "0.1.0",
  "target_status": "planned",
  "candidates": [
    {
      "preset_id": "local_ollama_model",
      "user_inputs": {
        "model_id": "local_workstation_coder",
        "upstream_model": "qwen2.5-coder:14b",
        "endpoint_url": "http://localhost:11434/v1",
        "delegation_tier": "routine_local",
        "description": "Local workstation coding model slot for routine microsteps."
      }
    },
    {
      "preset_id": "scoped_inline_skill",
      "user_inputs": {
        "skill_id": "release-notes-draft",
        "steps": ["release_notes"],
        "applies_to_harnesses": ["dev"],
        "delegation_tier": "routine_local",
        "summary": "Summarize merged milestone slices into concise affirmative release notes.",
        "instructions": "Read verified commit and catalog summaries and emit one concise release note entry."
      }
    },
    {
      "preset_id": "reusable_cli_or_mcp_tool",
      "user_inputs": {
        "tool_id": "mcp-docs-index",
        "category": "documentation",
        "adapter_type": "mcp_server",
        "mcp_server": "docs_index_mcp",
        "delegation_tier": "routine_local",
        "description": "Read-only documentation index server supporting structured catalog lookup."
      }
    }
  ]
}
```

4. In a fresh builder session, validate each staged candidate deterministically via `validate_guided_onboarding_submission(candidate["preset_id"], candidate["user_inputs"])` (from `src/mprovenAI/harness/onboarding.py`) or batch-validate rendered records via `validate_catalog_entry_onboarding_batch`, commit validated `"planned"` entries to their target catalogs, and run scoped checks (`python -m mprovenAI.harness.run_gates --changed-files catalogs/<target>.json`) ahead of full pre-PR verification.

## Future Roadmap & Enterprise Guardrails Governance

Future work is prioritized dynamically by compounding value via the **Roadmap prioritization policy** in `catalogs/roadmap.json` (**Roadmap catalog** — currently active Slice 5.8.5 non-technical setup walkthrough, Ollama readiness prompting, and multi-backend secret resolvers plus near-term planned Slice 5.9 claim-vs.-execution/hallucination verification ahead of deferred Slice 5.10 normalized catalog storage evaluation across SQLite, PostgreSQL, and DuckDB, while completed Milestone 5 Slices 5.1–5.8.4 reside in `catalogs/roadmap_completed.json`), alongside GitHub Issues (`markprovenzano/mprovenAI`), and backed by `"status": "planned"` catalog entries across five tracks:

1. Onboarding, Guided Secret Setup, Live Multi-Tier Execution & Deferred Storage Scale: preserve safe **Guided secret setup**, preset onboarding, live multi-tier execution (Slices 5.8.3–5.8.4, `#67`–`#68`), and explicit Ollama-readiness walkthroughs with Bitwarden, OS keyring, and env resolvers (Slice 5.8.5), then revisit deferred normalized relational/analytical storage principles across SQLite, PostgreSQL, and DuckDB (Slice 5.10) behind `adapters/` once catalog and RL trajectory volumes cross empirical scale triggers.
2. Multi-Agent Review, Claim Verification & Ratchet Automation: activate deterministic claim-vs.-execution and hallucination verification gates (Slice 5.9), **Council** arbitration (`council_review`), **Crawling review** stale-gate detection (`crawling_review`), automated **Gate ratchet check** promotion workflows, and human escalation flows.
3. Hardened ML / RL Policy Tuning: collect verified trajectory records (`emit_telemetry`) in `shadow_eval` mode, train offline contextual bandits (`contextual_bandit_router`) and stage/skill priority weights strictly inside locked deterministic safety bounds.
4. Enterprise Guardrails (Open-Source First): activate SSO/OIDC and RBAC/ABAC (`keycloak`), rotating secrets (`openbao`, `infisical`), ephemeral container sandboxes (`docker-sandbox`), PII filtering (`presidio`), Postgres/Redis checkpointing, distributed tracing (`opentelemetry`, `langfuse`, `arize-phoenix`), durable workflow queues (`temporal`), and supply-chain checks (`pip-audit`, `trivy`, SBOM, signed commits).
5. Product Separation: separate developer-focused **Dev harness** workflows from non-technical end-user **Prod harness** experiences with strict tenant isolation.
