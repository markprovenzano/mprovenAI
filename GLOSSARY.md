# mprovenAI

A system that puts multi-agent capabilities in the hands of non-technical users. Agents remain completely stateless; the only durable state lives in an external ledger that is the single source of truth. Every layer (deterministic gates, models, humans) is assumed fallible; the system crawls for inconsistencies. The system is multi-user and agnostic: each user has their own configuration; personal model, tool, and setting choices stay outside core code.

## Language

**Agent**:
A single invocation of a model that receives a complete prompt and returns a complete response. It holds no memory of previous calls.

**Stateless agent**:
An **Agent** that holds no mutable state between invocations. Any information it needs must be passed in the prompt for that call.

**Ledger**:
The single source of truth (database or versioned file, shaped by `catalogs/schemas/ledger.json`) that records current phase, open questions, artifacts, attempt counts, and audit log. Only the **Harness** (or a tightly controlled adapter) writes to it.

**Harness**:
The software layer around the model (`src/mprovenAI/harness/harness.py`) that drives one micro-step: loads the current **Ledger** state, projects a minimal context, invokes at most one **Agent** (or a pure handler), runs all **Deterministic gates**, validates the proposed delta, and commits. Preferred industry-standard term (Agent = Model + Harness). Runner is acceptable when the context is clearly the loop itself. The sequence of stages expands or contracts dynamically from `catalogs/harnesses.json` and goal parameters while keeping core deterministic safety invariants locked. A capable model may be given a wider card that covers more than one step when explicitly chosen; the default remains one primary output.

**Adaptive loop policy**:
The structured `adaptive_loop_policy` configuration inside `catalogs/harnesses.json` governing whether a **Harness** may dynamically expand optional stages (`adversarial_review`, `gate_ratchet_review`, `human_approval_gate`, `emit_telemetry`), contract permitted stages for lightweight or read-only goals, and scale iteration bounds (`allow_iteration_scaling`) within `[min_iterations, max_iterations_cap]`. Omitting `adaptive_loop_policy` enforces fail-closed defaults disabling expansion, contraction, and iteration scaling.

**Approval policy**:
The structured `approval_policy` configuration inside `catalogs/harnesses.json` declaring human confirmation behavior (`mode`: `none`, `on_mutation`, `on_high_stakes`, or `always`; `trigger_conditions`; and `approver_role`) evaluated declaratively from catalog fields alongside goal `complexity` and `require_human_approval` with zero hardcoded harness-name branches in Python.

**Schema maturity**:
The lifecycle classification (`"stable"` or `"provisional"`) declared in `catalogs/meta.json` and individual catalog schemas to distinguish enduring core contracts from experimental RL, quota, and roadblock fields subject to empirical refinement.

**Goal context**:
A strict schema-validated invocation envelope (`catalogs/schemas/goal_context.json`) passing goal complexity, provisional task priority, capability requirements, privacy tier, budget/latency bounds, and mutation triggers into an adaptive **Harness** loop.

**Usage snapshot**:
A pure, caller-supplied quota and budget reading (`catalogs/schemas/usage_snapshot.json`) exposing remaining spend, per-slot rate/token headroom, cooldown timestamps, and slot health to stateless routers. Live retry and fallback updates are governed declaratively by the active **Usage update policy** (`apply_usage_snapshot_update`) without mutating caller input dictionaries.

**Retry pacing mode**:
The selectable `pacing_mode` setting in `catalogs/resilience.json` (and `catalogs/schemas/goal_context.json`) choosing between non-blocking deterministic backoff recording (`schedule_only`, default in tests) and invoking an injectable `sleep_fn` (`sleep_enabled`), enabling comparative evaluation across modes without hardcoding sleep behavior in harness code.

**Usage update policy**:
The selectable `usage_update_policy` configuration in `catalogs/resilience.json` (`mode`: `none`, `in_memory_retry`, or `propagate_to_caller`; `rate_limit_cooldown_seconds`; `offline_cooldown_seconds`; `mark_degraded_on_timeout`) controlling whether `usage_snapshot` remains static, updates isolated per-run retry/fallback state, or propagates schema-valid updated cooldown and quota snapshots to callers and across `run_loop` iterations.

**Roadblock record**:
A structured, redacted capture payload (`catalogs/schemas/roadblock_record.json`) emitted via `roadblock_callback` and persisted according to the active **Roadblock persistence policy** whenever deterministic gates block, adversarial review surfaces disagreement, human approval declines, or resilience circuit breakers trip, feeding the automated roadblock-to-gate ratchet loop.

**Roadblock persistence policy**:
The selectable `roadblock_persistence_policy` catalog configuration in `catalogs/harnesses.json` (paired with `roadblock_jsonl_queue` in `catalogs/memory.json`) exposing alternative persistence modes (`ledger_embedded`, `companion_jsonl`, `dual_ledger_and_jsonl`, `callback_only`) and entry bounds so callers and future RL loops choose storage trade-offs dynamically outside core Python code.

**Projection profile**:
A selectable entry in `catalogs/input_formats.json` (`compact_phase_slice`, `minimal_ledger_slice`, `expanded_retry_slice`, `audit_review_slice`, `artifact_diff_slice`) supplied explicitly by the caller into pure **Context projection** (`src/mprovenAI/projection/project.py`) to configure whitelisted Ledger fields, retry-context hydration, list bounds, serialization format, token caps, and truncation strategy with zero I/O imports inside `projection/`.

**Audit verdict**:
A strict Draft 2020-12 structured checker handoff (`AuditVerdict`, shaped by `catalogs/schemas/audit_verdict.json` and registered as `audit_verdict` in `catalogs/output_formats.json`) evaluated fail-closed by `adapters/model_check_parts/verdict.py` (`validate_audit_verdict`, `classify_audit_verdict`, `extract_structured_verdict_json`, and `normalize_canary_audit_verdict`) ahead of free-text regex parsing so mismatch checkers ground approvals, requested changes, and blocks in explicit `mismatches`, `unverified_claims`, `scope_violations`, `blocking_gate_ids`, `confidence`, and a `plain_english_summary`. When `expect_audit_verdict` is active, `adapters/model_check_parts/prompt_assembly.py` prepends the active compact `audit_verdict_envelope_block` so the checker emits only the schema-required keys and a one-sentence `plain_english_summary`. For direct reviewer canaries, `adapters/eval_parts/canary_runner.py` aligns the canary system instruction to the active baseline or specialist contract, recovers prose-wrapped JSON objects, and projects valid structured canary verdicts through `normalize_canary_audit_verdict` so compliant canary runs keep accurate verdict status and defect taxonomy. The `audit_verdict_contract` benchmark assembles that same envelope onto the drafter prompt, including the schema enum, boolean, number, and string-array types, so the prompt matches the strict grader. `adapters/model_check_parts/verdict_repair.py` performs one bounded repair retry that feeds the exact `validate_audit_verdict` consistency findings back to the checker, then one healthy distinct-checker failover when that slot is unpinned; a verdict that stays inconsistent blocks the run and rolls the workspace back.

**Shadow evaluation**:
Counterfactual routing evaluation (`evaluate_shadow_routing` in `src/mprovenAI/harness/routing.py`, governed by `shadow_mode` and `log_counterfactuals` in `catalogs/routers.json`) that scores alternative candidate slots or cataloged routers alongside active deterministic routing and logs propensity scores and agreement metrics inside **RL trajectory record** telemetry while preserving active selection unchanged.

**Dev preflight check**:
An active, non-blocking deterministic advisory check (`dev_preflight_check` in `src/mprovenAI/harness/code_checks.py` and `run_gates.py`) verifying local `.venv`, `pre-commit`, and `PYTHONUTF8`/`PYTHONPATH` prerequisites and emitting actionable guidance without causing CI false failures.

**RL trajectory record**:
A compact, schema-validated step transition payload (`catalogs/schemas/rl_trajectory_record.json`) emitted across both passing (`committed`, `reviewed`) and `blocked` microstep outcomes, capturing `harness_id`, `step_name`, `phase_before`, `phase_after`, `status`, catalog-weighted `reward_signal`, `goal_complexity`, and provisional RL and comparative evaluation fields (`loop_topology_id`, `selected_delegation_tier`, `input_tokens`, `output_tokens`, `total_tokens`, `attempt_count`, `attempted_models`, `pacing_mode`, `sleep_applied_ms`, `usage_update_mode`, `usage_updates_applied`).

**RL tuning policy**:
The structured `rl_tuning` or `rl_policy` configuration inside `catalogs/harnesses.json` and `catalogs/routers.json` defining reward weights, policy modes (`deterministic_only`, `shadow_eval`, `offline_bandit`, `online_constrained_rl`), exploration bounds, and locked deterministic safety invariants for future machine-learning and reinforcement-learning optimization loops.

**Dev harness**:
A harness variant used by developers and trusted models to work *on* the system itself (updating architecture, gates, skills, catalogs, and source of truth). Distinct from the **Prod harness** that end users interact with.

**Prod harness**:
A harness variant that end users interact with. It operates strictly *in* the system under the rules and gates established by the **Dev harness**. Non-technical users interact with the Prod harness only.

**User configuration**:
Per-user settings (preferred models, tools, password stores, coordination layers, weights, budgets, output format preferences, etc.) that are completely isolated. The system ships with core defaults only; each end user supplies or selects their own.

**Core skill**:
A narrow, universal execution skill defined inline in `catalogs/skills.json` (`is_core: true`) that every microstep inherits by default: `compact-handoff`, `one-primary-output`, `positive-framing`, and `scope-to-projected-slice`. Broader governance and review skills (`glossary-compliance`, `source-of-truth-alignment`, `surface-disagreement`) activate selectively via `steps` and `applies_to_harnesses` so lean microstep runs stay focused.

**Skill**:
A versioned, isolated contract stored inline in `catalogs/skills.json` (the sole single source of truth; the legacy `skills/` directory is retired) that tells an **Agent** how to perform one kind of step, plus its context requirements, output contract, and exit conditions. Narrow **Core skills** apply universally while step, governance, and review skills load selectively by `steps` and `applies_to_harnesses`.

**Adapter boundary**:
The strict architectural boundary isolating external model transports, multi-backend secret-store resolvers (`SecretResolverRegistry`, `BitwardenSecretResolver`, `OsKeyringSecretResolver`, `EnvSecretResolver`, `build_default_secret_resolver_registry`), fallback-chain and routing-bound execution (`build_fallback_step_handler`, `build_routed_step_handler`, `build_live_execution_handler`), explicit Ollama readiness prompting and slot capability helpers (`assess_ollama_readiness`, `build_end_user_setup_walkthrough`, `list_model_slots_by_capability`, `resolve_model_slot_profile`), read-only model-check monitoring (`adapters/model_check.py`: `run_model_check`, `run_drafter_and_checker`), and telemetry exporters under `adapters/` (`adapters/contracts.py`, `adapters/secrets.py`, `adapters/transport.py`, `adapters/onboarding.py`, and `adapters/model_check.py`) outside `src/mprovenAI/`. Core runtime modules keep zero imports from `adapters/` (enforced by the **Module boundary check**), while callers compose concrete adapters at the edge into dependency-inverted `StepHandler` and `TelemetryCallback` callables.

**Generic transport adapter**:
The stdlib-only HTTP `ModelAdapter` implementation (`GenericCatalogModelAdapter` in `adapters/transport.py`) that constructs outbound URLs (collapsing overlapping leading path segments across base and versioned endpoints, and interpolating optional `endpoint_secret_vars` placeholders on `endpoint_url` and `models_discovery_url` strictly at runtime via `adapters/transport_parts/endpoint_vars.py` while scrubbing resolved secret values from errors, probes, logs, and caches), configurable HTTP headers and non-urllib `User-Agent` defaults (`DEFAULT_USER_AGENT`, `merge_http_headers`, catalog `default_headers` and `user_agent`), JSON payloads, catalog/adapter-configurable multi-path GET reachability probes (`probe_endpoint_reachability`, `resolve_probe_paths`, `urllib_http_get_probe` falling back across 404/405 subpaths while halting immediately on 401/403, 5xx, and offline errors), and cost estimates strictly from `catalogs/models.json` parameters (`endpoint_url`, `endpoint_secret_vars`, `upstream_model`, `api_path`, `health_paths`, `auth_header`, `auth_scheme`, `user_agent`, `default_headers`, sampling bounds, and pricing), classifies offline, timeout, WAF/User-Agent 403 blocks (such as Cloudflare Error 1010), and quota-exhausted responses into structured `AdapterTransportError` exceptions with plain-English guidance, and resolves `secret://` credentials strictly at the outbound edge with zero hardcoded model, router, or secret-backend identifiers.

**Capability labels**:
The normalized declarative metadata stored in the **Model capabilities catalog** (`catalogs/model_capabilities.json`, validated by `catalogs/schemas/model_capabilities.json` and joined by `model_id` foreign key to `catalogs/models.json`) classifying `runtime_class`, `provider_family`, `workflow_roles` (such as `drafter` and `mismatch_checker`), `strengths`, `speed_tier`, and `cost_profile` for scalable catalog filtering, onboarding, and provider switching across local Ollama, NVIDIA NIM, and Groq with minimal manual overrides.

**Model capabilities catalog**:
The strict Draft 2020-12 companion catalog (`catalogs/model_capabilities/`, canonical key `catalogs/model_capabilities.json`, sharded into `01_local_capabilities.json` and `02_cloud_capabilities.json`, validated by `catalogs/schemas/model_capabilities.json` and protected under `long_term_foundation` in `catalogs/meta.json`) storing normalized **Capability labels** keyed by `model_id` outside `catalogs/models.json` and verified continuously by `catalog_normalization_gate`.

**Onboarding profiles catalog**:
The strict Draft 2020-12 centralized onboarding catalog (`catalogs/onboarding_profiles/`, canonical key `catalogs/onboarding_profiles.json`, sharded into `01_policy_and_patterns.json`, `02_secret_profiles.json`, `03_local_model_profiles.json`, and `04_cloud_model_profiles.json`, validated by `catalogs/schemas/onboarding_profiles.json` and protected under `long_term_foundation` in `catalogs/meta.json`) storing declarative vendor-agnostic `non_chat_model_patterns`, `non_chat_modality_patterns` (mapping lowercase tokens to explicit non-chat modalities `completions_fim`, `ner_extraction`, `batch_endpoint`, `audio_tts`, `audio_stt`, `embeddings`, `rerank`, `moderation`, `image_video`, `document_parsing`, and `translation`), `modality_eval_harnesses` (mapping each specialized modality to its `required_harness` and activation status for the **Capability-gated holding pen**), `access_gate_error_patterns`, and `non_chat_endpoint_error_patterns` alongside per-entity onboarding metadata (`deployment_mode`, `requires_api_key`, `endpoint_template`, `probe_endpoints`, `default_upstream_model`, `local_runtime_hint` for `models.json`; `ref_template`, `storage_boundary`, `setup_steps`, `verification_command_hint`, `supports_guided_setup` for `secrets.json`) keyed by `(entity_catalog, entity_id)` so domain catalogs stay free of embedded onboarding workflow definitions. `probe_endpoints` drives dynamic local endpoint discovery across Ollama (`:11434`), llama.cpp (`:8080`), LM Studio (`:1234`), and vLLM (`:8000`) whenever `MPROVENAI_LOCAL_ENDPOINT` is unset.

**Catalog normalization gate**:
An active blocking **Deterministic gate** (`catalog_normalization_gate` in `catalogs/gates.json`, `src/mprovenAI/harness/catalog_hygiene.py`, and `run_gates.py`) enforcing declarative `normalization_policy` rules across `catalogs/*.json` and `catalogs/schemas/*.json` so domain catalogs omit embedded onboarding workflow definitions and retired inline fields, onboarding preset templates stay normalized, and companion catalogs (`model_capabilities.json`, `onboarding_profiles.json`) preserve strict foreign-key referential integrity.

**Secret reference**:
An opaque logical URI (`secret://<adapter_id>/<scope>/<key_name>`) recorded in catalogs and passed across the **Adapter boundary** so `src/mprovenAI/`, the **Ledger**, projected prompts, roadblocks, and telemetry stay free of raw credentials while `SecretResolver` resolves credentials strictly at the outbound adapter edge behind a redacting `SecretValue` wrapper.

**Runtime secret redaction gate**:
An active blocking **Deterministic gate** (`runtime_secret_redaction_gate` in `catalogs/gates.json`, `src/mprovenAI/harness/runtime_policy.py` with focused helpers in `src/mprovenAI/harness/policy/`, and `run_gates.py`) verifying that projected prompts (`pre_call_gates`), candidate step decisions and **Ledger** snapshots (`post_call_gates`), roadblocks, and exported **RL trajectory record** payloads (`emit_telemetry`) stay free of unredacted secret patterns and PII patterns.

**Model activation gate**:
An active blocking **Deterministic gate** (`model_activation_gate` in `catalogs/gates.json`, `src/mprovenAI/harness/code_checks.py`, and `run_gates.py`) validating `catalogs/models.json` cross-referenced with `catalogs/secrets.json`, `catalogs/telemetry.json`, `catalogs/input_formats.json`, and `catalogs/harnesses.json` for adapter readiness, token-window bounds, acyclic `fallback_chain` graphs, valid `secret://` **Secret reference** entries, `privacy_tier` alignment, and active redaction compliance while permitting planned or empty model catalogs.

**Handoff**:
A compact, self-contained document or structured card that an agent produces so a fresh agent can continue the work without conversation history. Every agent produces a handoff as part of its exit conditions. Specific handoff procedures (format, required fields, next skills) live in catalogs and are selected according to the current inputs, outputs, and harness.

**Multi-source pipeline check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` that flags a multi-source payload lacking required source fields or a contiguous order sequence. The check returns True on hit and adds zero new architecture layers.

**Disagreeable crawl check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` that flags a fetched or crawled source input lacking required trust markers (`source_url`, `fetched_at`, `content_hash`). The check returns True on hit and adds zero new architecture layers.

**Disagreeable harness check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` that flags a candidate claim or output lacking an adversarial challenge marker. The check returns True on hit and adds zero new architecture layers.

**Agnostic tooling check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` that validates a tooling selection against the language-agnostic contracts recorded in the **Tools catalog**. A valid selection names a known contract and a listed implementation, keeping concrete tools replaceable.

**Multi-user agnostic check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` that validates a configuration payload remains tenant-neutral: it carries an owner identifier and keeps personal setting keys absent from shared context. The requirement is recorded as the `multi_user_agnostic` entry in the **Principles catalog**.

**Output-format selection check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` that validates an output-format selection against the hard-bound entries in `catalogs/output_formats.json`: `state_of_union_card` for a human recipient and `compact_ledger_delta` for a machine recipient. It flags a recipient/format mismatch or a missing required format field.

**Failure-mode safeguard check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` that flags common failure-mode risks drawn from the **Failure catalog** (missing handoff summary, source-of-truth mismatch on a domain change, raw conversation-history keys, or negative-framing markers).

**Handoff presence gate**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` verifying that every primary-output delta carries a non-empty `handoff_summary`.

**README reflection loop**:
A dedicated entry point (`src/mprovenAI/harness/reflect_readme.py`) outside the main **Harness** loop that consults `catalogs/file_relationships.json` to read live catalog status (`catalogs/gates.json`) alongside sanitized **Public snapshot** metrics (`docs/public_snapshot.json`), refreshing both the marker-delimited derived status block and the verified Shields.io coverage badge (linking to Codecov) inside `README.md`.

**Domain-term check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` verifying that newly introduced domain terms (bolded headers) in target files have a matching definition in `GLOSSARY.md`. Ordinary English words, file names, and catalog section names are left undefined. Terms defined in the same change count as defined.

**Context projection**:
A pure function (`src/mprovenAI/projection/project.py`) that, given the **Ledger** and the name of the current microstep, builds the exact minimal prompt the **Agent** is allowed to see. Conversation history stays outside the projected prompt.

**Deterministic gate**:
A zero-token check (schema validator, linter, type checker, unit test, AST rule, glossary-compliance check, source-of-truth drift check, negative-framing detector, secret scan, etc.) that runs on every candidate output ahead of any model gate and ahead of committing to the **Ledger**. Gates are themselves assumed fallible and are kept in sync with the source of truth; stale or disagreeing gates are surfaced for review. Negative constraints live here rather than in prompts. Gates consult the **Failure catalog** for known failure patterns. Deterministic-gates-first is a Harness runtime invariant, not an agent skill.

**Claim verification**:
The active zero-token **Deterministic gate** (`claim_vs_execution_verification` in `catalogs/gates.json`, implemented by `verify_execution_claims` in `adapters/dogfood_parts/claim_verification.py` and wired from `adapters/dogfood_parts/loop.py`) that cross-checks explicit drafter file, symbol, and command claims against the applied file set, `ast` symbols in changed Python files, and sandboxed verification receipts. Multi-step tool calls, file reads, searches, and verified symbols are grounded in structured receipts from `dispatch_catalog_tool` in `adapters/sandbox_parts/dispatch.py`. Ungrounded claims surface redacted `unverified_claims` and roll the workspace back ahead of human approval.

**Quota governor**:
The catalog-driven AIMD concurrency and throughput pacer (`adapters/quota.py`, helpers in `adapters/quota_parts/` including `pools.py`) that acquires atomic per-bucket and shared provider pool concurrency permits before each non-loopback cloud HTTP exchange shared by `eval_sweep`, `model_check`, `dogfood`, and `triage`. Live rate-limit headers (`x-ratelimit-limit-*`, `x-ratelimit-remaining-*`, `x-ratelimit-reset-*`, `retry-after`) tag the observation `quota_source: provider_header`, proactively pace when remaining requests or tokens reach zero, and dynamically bound concurrency by observed headroom. Duration strings such as `6s`, `500ms`, `1m30s`, and `2m`, plus RFC 7231 HTTP-date `Retry-After` values, convert to non-negative whole seconds. Absent or unparseable headers pace from the slot `rpm_limit` / `tpm_limit` and the active `aimd_adaptive` policy in `catalogs/resilience.json`, tagging `quota_source: catalog_fallback` and using `default_cooldown_seconds` when a header value stays unparsed. HTTP 429 errors surface redacted provider body details alongside `retry_after_seconds` and `quota_source` (`adapters/transport_parts/status.py`, `adapters/eval_parts/failure_reasons.py`), escalate bucket and pool cooldowns across consecutive 429 streaks (`consecutive_pressure`, persisted across sweeps in `ledger/quota_state.json`), and detect daily or free-tier quota-exhaustion responses (`detect_quota_exhaustion_scope`, `daily_quota_cap`) to persist extended cooldowns (`DAILY_QUOTA_COOLDOWN_SECONDS`). Shared provider pools (derived dynamically from provider, endpoint host, and secret ref or optional catalog `quota_pool_key`) coordinate shared account concurrency, arbitrary multi-window quota tracking (`quota_windows` in `catalogs/schemas/models.json`, `adapters/quota_parts/windows.py`, normalizing legacy `rpm_limit` / `tpm_limit` / `daily_request_limit` entries across `1m`, `5h`, `24h`, or unlimited windows), effective headroom, and headroom-triggered trickle spacing (`adapters/quota_parts/trickle.py`, `adapters/quota_parts/headroom.py`, `adapters/eval_parts/pool_constraints.py`) computed strictly when live headers (`x-ratelimit-remaining-*`, `x-ratelimit-reset-*`, `retry-after`) or tracked window utilization cross `low_headroom_ratio` or active 429 pressure occurs (healthy pools with open headroom scale freely under AIMD concurrency with zero preemptive tier throttling, and persisted `remaining_requests` / `remaining_tokens` expire automatically once `now >= headroom_reset_at` after window rollover), plus 429 backoff across sibling slots such as NVIDIA NIM (`cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b` and `cloud_nvidia_nim_nemotron_3_5_lightning_30b_a3b`) and single-project Gemini slots while explicit `quota_bucket_key` entries preserve per-model RPM buckets. Eval sweeps inspect open bucket, pool, and slot cooldowns ahead of outbound calls via non-blocking `peek_slot_cooldown_detail`, separating genuine HTTP 429 / quota-reset `skipped_pool_cooling` (`SKIPPED_POOL_COOLING`) from slot-scoped `skipped_slot_timeout_cooling` (`SKIPPED_SLOT_TIMEOUT_COOLING`) above the catalog-declared `sweep_cooldown_skip_seconds` threshold, isolate high-latency cloud slots per slot (combining catalog priors with empirical feedback, warehouse, and rolling P95 telemetry for bounded slow-lane timeout headroom) and constrained-pool variant jobs per pool via `SlowLaneGate`, run per-job timeouts on daemon threads (`invoke_with_job_timeout`) so timed-out HTTP workers return cleanly on interpreter exit, load slow-lane cutoffs, bounded `slot_timeout_cooldown_seconds`, and local cold-load timeout headroom declaratively from `catalogs/eval_benchmarks.json` (`eval_runtime_policy`), query Ollama `/api/ps` read-only (`adapters/onboarding_parts/local_vram.py`, capturing loaded tags and `size_vram` with safe tag-transition fallback when unavailable) to tag strictly local drafter runs as `preloaded_warm` vs `cold_load` with measured `cold_load_overhead_ms` while keeping cloud drafters at `local_load_state=None` even when serialized behind a local checker lock, score candidate checkers through one unified VRAM-aware empirical cost/utility model (`adapters/eval_parts/checker_scoring.py`, `adapters/model_check_parts/reviewer_routing.py`, adding `vram_eviction_penalty_ms` when a candidate shares a local loopback host outside co-resident VRAM), partition local pass-1 batches dynamically from `remaining_wall_clock_ms` and warm/cold latency (`adapters/eval_parts/local_budget_slice.py`) while keeping each model tag contiguous (ordered least-sampled-first in coverage mode), record slot-scoped timeout cooldowns when a cloud job times out, and short-circuit repeated HTTP 429 or timeout targets cleanly using catalog-declared `eval_runtime_policy` thresholds. HTTP 503, `model_unavailable`, and `provider_timeout` open a cooldown only for that slot's fault key, so one degraded model leaves healthy siblings on the same API key at full concurrency. Dynamic slot selection reads open bucket, pool, and slot cooldowns before an HTTP request. Clean successes recover additively. Redacted bucket, pool, and slot-cooldown state persists atomically at `ledger/quota_state.json` (overridable with `MPROVEN_QUOTA_STATE_PATH`, and kept off that live file during unit tests) and reloads on startup. The summary card lists every active current-catalog bucket, every active shared pool, every hot non-catalog bucket with `cooldown_seconds > 0`, and every open slot cooldown without silent truncation. External routers receive redacted observations through `QuotaObservationHook`.

**Golden eval benchmark**:
The catalog-driven deterministic task suite (`catalogs/eval_benchmarks.json`, schema `catalogs/schemas/eval_benchmarks.json`) that `python -m adapters.eval_sweep --benchmark` or `--suite <suite_id>` runs through the governed transport and **Quota governor** path. Cases cover structured audit-verdict and handoff compliance, claim-versus-execution honesty, boundary and disagreeable-challenge compliance, and surgical edit accuracy. Graders apply exact, regex, AST, schema, claim, and boundary checks. Opt-in `--save-baseline` records a redacted baseline under `ledger/eval_baselines/` (outside `catalogs/`) and later runs flag pass-rate and latency regressions against that baseline. `adapters/eval_parts/pareto.py` adds per-domain capability scores, the **FinOps Pareto frontier**, and multi-judge verbosity and checker-skew calibration. **Verifier bias calibration** and the **Silent-drift guard** extend that path with position-swap, self-preference, rubber-stamp, and rolling held-out comparisons. Checker infrastructure faults (`model_unavailable`, `provider_timeout`, `rate_limit_exceeded`) stay off the drafter pass rate and reward, and `--rotate-checker` skips a checker after repeated infrastructure faults. The compact scoreboard surfaces the benchmark summary, per-slot rubric versus checker-disagreement case review, and the Pareto frontier.

**Golden trajectory**:
A strict Draft 2020-12 full-run assertion contract stored in `catalogs/golden_trajectories.json` (validated by `catalogs/schemas/golden_trajectory.json` and registered in `catalogs/meta.json` and `catalogs/gates/`) and graded deterministically by `adapters/eval_parts/golden_trajectories.py` (`python -m adapters.eval_sweep --golden-trajectories [--trajectory-input <path>]`). Each contract evaluates full multi-step execution traces across tool calls (`subsequence`, `unordered_contains`, `forbidden`, `count_range`), retrieved context (`must_include_paths`, `must_not_include_paths`, `max_projection_tokens`), arrow-delimited `state_path` transition regexes, `final_diff` boundaries (`must_touch`, `must_not_touch`, `changed_lines_range`), zero-hit telemetry secret/PII redaction, budget ceilings (`max_tokens`, `max_cost_usd`, `max_wall_clock_ms`), and normalized `final_state` (`ADVANCED`, `HALTED`, or `BLOCKED`).

**FinOps Pareto frontier**:
The set of viable evaluated model slots that no other viable slot dominates across higher pass rate, lower median latency, and lower estimated token cost. Membership starts at the catalog `pareto_viability_floor` (default `0.5`), so zero-pass, sub-floor, and zero-millisecond timeout slots stay off the frontier. Median latency comes from passing responses. `adapters/eval_parts/pareto.py` computes the frontier from sweep runs, flags each slot in the redacted `routing_feedback` snapshot, and the scoreboard prints one compact frontier line. Per-domain capability scores for `schema_compliance`, `claim_honesty`, `boundary_compliance`, and `surgical_edit` travel with that snapshot so routing can prefer a fresh Pareto-optimal slot by domain, cost, and latency. Missing or stale feedback leaves catalog routing in place.

**Harness topology parity check**:
An active blocking **Deterministic gate** (`harness_topology_parity_check` in `catalogs/gates.json`, `src/mprovenAI/harness/catalog_hygiene.py`, and `run_gates.py`) enforcing that `catalogs/harnesses.json` omits retired inline `execution_stages` and resolves base stage sequences solely through `default_loop_topology_id` into `catalogs/loop_topologies.json`, while verifying active status alignment, `commits_state` parity, approval-policy alignment, and locked core safety stages.

**Catalog registry**:
The authoritative manifest (`catalog_registry` inside `catalogs/meta.json`, validated by `catalogs/schemas/meta.json`) indexing every JSON catalog under `catalogs/*.json` alongside its strict Draft 2020-12 schema path, collection key, unique identifier field, **Catalog retention class**, curation/split policy, and individual entry onboarding requirements.

**Catalog retention class**:
The durability classification (`protected_core`, `long_term_foundation`, `curated_operational`, or `ephemeral_staging`) declared per catalog in `catalogs/meta.json` and `catalogs/schemas/catalog_onboarding.json` so core and long-term foundational catalogs stay permanently retained across curation passes even when their entries remain `"planned"` or sparse.

**Catalog onboarding record**:
A strict Draft 2020-12 schema-validated record (`catalogs/schemas/catalog_onboarding.json`) evaluated deterministically by `validate_catalog_onboarding_record` ahead of admitting a new JSON catalog into `catalogs/`, verifying schema strictness, single-responsibility ownership, **Catalog retention class** rules, positive framing, and secret hygiene.

**Catalog entry onboarding record**:
A strict Draft 2020-12 schema-validated record (`catalogs/schemas/catalog_entry_onboarding.json`) evaluated deterministically by `validate_catalog_entry_onboarding` and `validate_catalog_entry_onboarding_batch` ahead of activating or selecting candidate model, tool, skill, or secret-adapter entries, verifying target schema compliance, unique entry IDs, positive framing, secret hygiene, `secret_setup` external-store confirmation, `delegation_tier` metadata, and cross-catalog checks (`model_activation_gate`, `tool_onboarding_check`, `skill_contracts_check`, `secret_adapter_onboarding_check`, `harness_topology_parity`, `roadmap_archiving_hygiene`).

**Idea triage**:
The command `python -m adapters.cli triage` (`adapters/triage_parts/`) that reads path notes and an optional idea-hopper Google Doc (ignoring bare title-only headings with zero body lines), classifies each **Intake item** into `mprovenai_catalog`, `mprovenai_roadmap`, `external_ideas`, or `skip`, and stages one checker-approved `"planned"` catalog batch. Classification, drafting, and stakes-based cross-provider reviewing (`adapters/model_check_parts/reviewer_routing.py`, governed by `reviewer_policy` in `catalogs/harnesses.json`) use the Pareto router and shared-pool headroom across healthy selectable slots, with secret-backend handoff and failover when a slot secret is missing, displaying `Drafter` and `Reviewers` (slot + provider + verdict) in compact CLI summaries and pull-request bodies. The default run leaves `catalogs/` unchanged and records progress in the **Triage ledger**. `--publish` opens a pull request on `markprovenzano/mprovenAI` after ingest, contract export, deterministic gates, fast pre-PR verification, and PR-diff card attribution (`adapters/triage_parts/attribution.py`), stamps remaining hopper sections, and removes only published catalog cards actually written to the PR diff from the hopper Google Doc via `adapters/triage_parts/gdoc_cleanup.py` unless `--keep-hopper-cards` is passed. `scripts/run_hopper.cmd` launches that published hopper run from the project virtualenv.

**Intake item**:
One normalized raw idea (`item_id`, `source_type`, `source_ref`, `title`, `raw_text`, `content_hash`) produced by a path reader or the idea-hopper Google Doc reader before **Idea triage** classification.

**Triage ledger**:
The resumable runtime document at `ledger/triage_ledger.json`, outside `catalogs/`, keyed by `content_hash`. Dry runs record staged entries (`published: false`, `ledger_state: "staged"`) so a following `--publish` run selects and publishes them, while `--reprocess-staged` re-runs staged dry-run entries and skips already-published entries. **Idea triage** skips hashes already permanently published unless `--reprocess` is set, and honors `--limit` so a large backlog runs in small batches. Checker-approved planned batches land under `ledger/triage_staged/`. A published run stores `latest_pr_url` on this ledger and marks its rows `published: true`. The gitignored `ledger/hopper_config.json` file stores the hopper `document_id` and a `service_account_file` path; the service-account JSON itself stays outside the repository.

**Ingestion contract**:
A deterministic markdown contract at `docs/INGESTION_CONTRACT.md` rendered by `python -m adapters.ingest --export-contract` (`adapters/ingest_parts/contract_export.py`) from `catalogs/schemas/*.json`, `adapters/ingest_parts/specs.py`, and the IDs currently stored in the catalogs. It records required fields, enums, the batch envelope, affirmative framing rules, and existing IDs so Gemini and NotebookLM batches stay aligned with the live catalogs. `.github/workflows/sync-ingestion-contract.yml` refreshes that file on `main` and `adapters/ingest_parts/gdoc_sync.py` replaces the configured Google Doc body using `GOOGLE_SERVICE_ACCOUNT_JSON` and `INGESTION_CONTRACT_DOC_ID` from GitHub Secrets. When either secret is absent, the publisher prints a plain-English notice and exits 0.

**Model-health maintenance**:
The catalog-driven detect, propose, and human-approved apply flow in `adapters/onboarding_parts/model_health.py` (with recency and variant-exclusion helpers in `model_health_signals.py` and `model_health_recency.py`), reached through `python -m adapters.cli maintain [--eval-traces PATH]`. It reads `ledger/quota_state.json`, `ledger/routing_feedback.json` (carrying per-slot `last_failure_at_utc` and `last_success_at_utc` emitted by `adapters/eval_parts/digest.py`), `ledger/eval_traces.jsonl` (wired automatically by `adapters.cli maintain` when present), and `catalogs/models/`, honors catalog `admission_policy.maintain_min_recent_failures` as the default floor, requires recent window evidence inside catalog `maintain_recency_window_seconds` and absence of recent healthy passes while suppressing stale undated cooldowns, intermittent transient timeout spikes (`intermittent_timeout_isolated`), recent healthy passes (`recent_healthy_passes`), stale timestamps (`stale_evidence_outside_window`), variant-scoped 400/404s, and non-chat `SKIPPED_BY_MODALITY` exclusions from triggering blanket slot-level `paused` proposals, lists reachable upstream model IDs from the slot `/models` probe when that endpoint answers, surfaces the strictly read-only **Local roster hygiene** advisory from `adapters/onboarding_parts/local_roster_hygiene.py`, and writes a shard when `--apply` is passed and the shard validates against its Draft 2020-12 schema.

**Canonical model lineage**:
The host-agnostic normalized model identity produced declaratively by `adapters/model_check_parts/model_lineage.py` from `model_lineage_policy` in `catalogs/eval_benchmarks/` (`01_core_benchmarks.json`), stripping provider namespaces, quantization tags, date stamps, and tuning suffixes while preserving parameter-size distinction for exact cross-host failover and runtime host separation (`runtime_host`) inside `eval_warehouse.sqlite` (`dim_models`, `v_model_behavior_dossier`).

**Canonical model family**:
The coarse family stem produced declaratively by `canonical_model_family` in `src/mprovenAI/harness/code_check_rules/distinct_model_family.py` and re-exported by `adapters/model_check_parts/model_lineage.py` from `model_lineage_policy` (`family_size_patterns`, `family_version_patterns`, `family_variant_suffix_tokens`) in `catalogs/eval_benchmarks/01_core_benchmarks.json`, stripping parameter-size tokens, version numbers, and tier/modality variant suffixes so siblings of the same model family collapse to one shared family identifier while exact **Canonical model lineage** stays distinct for cross-host failover.

**Distinct model-family gate**:
An active blocking **Deterministic gate** (`distinct_model_family_gate` in `catalogs/gates/01_core_framing_and_contracts.json`, implemented in pure stdlib `src/mprovenAI/harness/code_check_rules/distinct_model_family.py`, and enforced fail-closed at runtime across `adapters/model_check_parts/gate_loop.py`, `reviewer_diversity.py`, `feedback_routing.py`, and `adapters/pipeline_parts/routing.py`) verifying that Drafter and Checker slots on a single job use both distinct canonical providers and distinct **Canonical model family** stems ahead of invoking any checker unless an explicit `--allow-same-family` / `allow_same_family=True` opt-in is supplied, while keeping **Warehouse model self-graduation** free to onboard multiple verified models from the same provider or family into the catalog.

**Local roster hygiene**:
The strictly read-only, data-driven advisory section (`adapters/onboarding_parts/local_roster_hygiene.py`, governed by `local_roster_hygiene_policy` in `catalogs/eval_benchmarks/`) surfaced by `python -m adapters.cli maintain` that combines live discovered local Ollama tags, catalog and runtime-resolved slot references, `classify_model_modality` utility detection, and empirical `eval_warehouse.sqlite` pass and latency stats to protect non-chat utility tags, under-sampled or passing unreferenced onboard candidates (including unreferenced high-pass heavy tags labeled `Onboard candidate (passing unreferenced)`), actively referenced tags, and referenced high-accuracy heavy tags above `high_pass_keep_floor` while highlighting genuinely weak or slow unreferenced tags for human pruning with Ollama and `catalogs/` completely unmutated.

**Models discovery URL**:
The optional catalog field `models_discovery_url` on a **Models catalog** slot (`catalogs/schemas/models.json`) that `adapters/onboarding_parts/discovery_url_probe.py` probes directly for `/models` discovery, interpolating `endpoint_secret_vars` at runtime, keeping cache keys and logs on the unexpanded template URL, parsing `"result"` listing envelopes, preferring a slug `name` when `id` is a UUID, and extracting nested `task.name` into compact modality metadata. Slots that omit the field keep probing `endpoint_url` plus `health_paths`.

**Compute cloud bench**:
The strictly read-only ranked inventory (`build_provider_model_bench` in `adapters/quota_parts/compute_cloud_bench.py`, surfaced by `python -m adapters.cli doctor --compute-cloud`) joining non-paused, non-retired ready `catalogs/models/` slots unified through `canonical_provider_key` (or concrete configured slots in standalone calls while excluding unconfigured template placeholders), optional `ledger/provider_models_cache.json` discovery metadata, optional `(slot_id, normalized_upstream_model)` `eval_warehouse.sqlite` signals with highest-sample slot fallback / `routing_feedback.json` sample counts, doctor `ready_local_slots` / `ready_cloud_slots` / `resolved_local_models`, and live **Quota governor** plus **Telemetry admission gate** state into a redacted per-provider list distinguishing `ready`, `cooling` (`headroom_ratio == 0.0`), and `standby` (`headroom_ratio > 0.0` outside `ready_pools`) statuses alongside verified-first chat models, honest unverified labels, persisted epoch cooldown headroom, metadata-filtered discovered candidates, live pool headroom ratios, observed token efficiency, and true 2+-host cross-host failover lineages, with `catalogs_mutated: False`.

**Headroom-aware routing**:
The closed-loop, catalog-governed smooth empirical scoring path (`posterior_quality_score`, `smooth_latency_fit`, `compute_candidate_cloud_score`, `rank_slots_with_compute_cloud`, and `resolve_lineage_host_alternatives` in `adapters/quota_parts/compute_cloud_scoring.py` paired with `load_calibrated_slot_weights` and `merge_empirical_slot_signals` in `adapters/quota_parts/compute_cloud_signals.py`, re-exported by top-level facade `adapters/quota_parts/compute_cloud.py`, wired into `select_pipeline_route`, `select_slots_with_feedback`, and `rank_candidates_with_feedback`, declared by `compute_cloud_routing_policy` in `catalogs/resilience.json`) that merges multi-sample `eval_warehouse.sqlite` signals, `ledger/analytics/reward_calibration.json` weights, and `ledger/routing_feedback.json` read-only into a sample-confidence-adjusted Beta-Binomial UCB/posterior utility weighted continuously by live headroom, token efficiency, and VRAM-aware latency fit (accounting for cold-load vs warm residency when `loaded_local_models` is available) and fails a cooling host over to an alternate host serving the same **Canonical model lineage** while Drafter/Checker selection enforces distinct provider and distinct canonical lineage with `catalogs_mutated: False`.

**Unified CLI**:
The thin entrypoint `python -m adapters.cli` with the verbs `doctor`, `check`, `ingest`, `build`, `maintain`, `onboard-model`, `discover-trending`, `scout-oss`, `drain`, and `triage`. `doctor` surfaces concise default counts for the **Model outage watchlist** and **Capability-gated holding pen** alongside `--show-paused`, `--show-watchlist`, `--show-deferred`, `--compute-cloud`, and `--quota` detail flags with zero catalog mutation. `drain` executes **Offline drain mode** (`adapters/quota_engine/drain_planner.py`) with `--for`, `--until`, `--until-reset`, `--mode`, `--wake-buffer-minutes`, `--use-post-reset-budget`, `--max-cost-usd`, `--secret-backend`, `--no-prompt`, `--dry-run`, and `--json`. `onboard-model` (`adapters/onboarding_parts/model_onboard_cli.py`, `model_onboard_synth.py`, `model_onboard_shards.py`, `model_onboard_exclusions.py`, `model_onboard_availability.py`, `model_onboard_warehouse.py`, and `model_onboard_pr.py`) defaults to a safe dry-run (`catalogs_mutated: False`) previewing provider-scoped shard selection, same-provider sibling inheritance (`quota_pool_key`, `quota_bucket_key`, `models_discovery_url`, `endpoint_secret_vars`, `quota_policy`, `rpm_limit`, `tpm_limit`, plus `--secret-backend`), empirical `eval_warehouse.sqlite` `eval_priors` seeding, and 3NF `model_capabilities` and `onboarding_profiles` companions, supporting `--from-warehouse [--min-samples N] [--min-pass-rate FLOAT] [--limit N] [--analytics-db PATH] [--open-pr]` for **Warehouse model self-graduation** and writing validated catalogs atomically when `--apply` is passed. `discover-trending` runs the read-only **Trending model scout** (`adapters/trending_model_scout.py`) with `--known-fit-only` and zero catalog mutation. `scout-oss` runs the read-only **OSS pattern scout** (`adapters/oss_scout.py`) with zero catalog mutation. `triage` records a dry run unless `--publish` is set. `scripts/run_hopper.cmd` is the double-click Windows launcher for `triage --from-gdoc --publish --limit 5`. Live `doctor`, `check`, `triage`, `build`, `maintain`, `discover-trending`, `scout-oss`, and `drain` runs offer a one-line Bitwarden unlock when that backend is selected, `BW_SESSION` is empty, and stdin is a terminal, and accept `--secret-backend` and `--no-prompt`. `--no-prompt` keeps the command non-interactive, and a returned session token stays in the process environment for that run. `doctor` and `check` use `--auto-probe`, and `check` also uses `--expect-audit-verdict`. `build` enables external-workspace checks when `--workspace` resolves outside the mprovenAI repository root. `python -m adapters.model_check`, `python -m adapters.ingest`, and `python -m adapters.dogfood` stay available beside it.

**Trending model scout**:
The strictly read-only, stdlib-only local and open-weight model discovery workflow (`adapters/trending_model_scout.py` with focused helpers `adapters/onboarding_parts/trending_http.py`, `adapters/onboarding_parts/trending_sources.py`, `adapters/onboarding_parts/trending_lineage.py`, and `adapters/onboarding_parts/trending_normalize.py`, exposed via `python -m adapters.cli discover-trending`) that polls public JSON feeds (Hugging Face Hub text-generation/GGUF trending models with optional runtime Bearer auth via `SecretResolverRegistry` for `secret://bitwarden/workspace/huggingface_api_token` and clean anonymous fallback, Ollama Library with non-fatal redacted skipping, and OpenRouter open-weight/zero-cost releases) using `DEFAULT_USER_AGENT` and explicit `# safety-invariant:` HTTP timeouts, deduplicates candidates through **Canonical model lineage** (`normalize_model_lineage` plus 4-digit MMDD snapshot-suffix stripping), filters non-chat entries through `classify_model_modality`, estimates 4-bit VRAM fit dynamically against `--vram-gb`, ranks confirmed `vram_fit_local=True` candidates ahead of unknown-size rows (with opt-in `--known-fit-only`), cross-checks `catalogs/models/` and `ledger/analytics/eval_warehouse.sqlite` read-only across `slot_id` and parameter-size suffix variants (isolated in unit tests), caches redacted raw results for 24 hours under gitignored `ledger/trending_models_cache.json`, ranks dynamically by relative popularity with zero static popularity cutoffs, and preserves `catalogs_mutated: False`.

**OSS pattern scout**:
The strictly read-only, stdlib-only adopt-before-build scouting workflow (`adapters/oss_scout.py` with focused helpers `adapters/oss_scout_parts/assessment.py`, `sources.py`, and `pipeline.py`, registered as active tool `oss-pattern-scout` in `catalogs/tools/05_observability_and_runtime_safety.json` and exposed via `python -m adapters.cli scout-oss`) that evaluates vetted open-source repositories, Google research notebook repositories, and legacy repository patterns for SPDX license compatibility (`approved`, `review_required`, `blocked`) and security fit (running `scan_untrusted_output` prompt-injection scanning, `scan_payload_sensitive_data` secret/PII checks, archive/risky-install guards, and bounded `# safety-invariant:` HTTP fetching via `adapters/onboarding_parts/trending_http.py`), previews adopted Draft 2020-12 `"planned"` tool entries through dry-run `ingest_candidate_batch(..., apply=False)`, optionally writes redacted adoption proposals strictly outside `catalogs/`, and guarantees `catalogs_mutated: False`.

**Warehouse model self-graduation**:
The catalog-driven batch model onboarding flow (`adapters/onboarding_parts/model_onboard_exclusions.py`, `model_onboard_availability.py`, `model_onboard_warehouse.py`, and `model_onboard_pr.py`, wired into `python -m adapters.cli onboard-model --from-warehouse`) that queries `eval_warehouse.sqlite` strictly read-only (isolated during unit tests and overridable via `MPROVEN_ANALYTICS_DB_PATH` or `--analytics-db`), aggregates rows per `(canonical_provider_key(provider), norm_model_key(upstream_model))` unifying `ollama` and `local_gpu` under `local_gpu` while keeping distinct cloud hosts independently graduatable, filters out non-chat modalities via `classify_model_modality`, existing catalog `model_id`s, provider-scoped catalog, `${VAR:-default}`-expanded, `onboarding_profiles.json`, and retired tombstones via `normalize_model_lineage`, watchlisted or paused entries in `ledger/model_watchlist.json`, absent local Ollama tags or vanished cloud models in `ledger/provider_models_cache.json`, and rows below dynamic sample and pass-rate floors from CLI flags or `catalogs/eval_benchmarks/`, routes non-NVIDIA cloud overflow to provider-safe general shards (`05_graduated_cloud_slots.json`), inherits same-provider sibling transport, quota-pool, discovery URL, and secret settings (aligning backends via `--secret-backend`), previews all 3NF changes dry-run (`catalogs_mutated: False`), writes validated catalogs atomically on `--apply`, and with `--apply --open-pr` verifies deterministic `run_gates` (rolling back atomically on any gate hit) ahead of opening a human-reviewed feature-branch pull request via `gh pr create --body-file`.

**Guided secret setup**:
The declarative onboarding and validation workflow combining `catalogs/secrets.json` (`preference_rank` and `recommended_tier`), centralized setup steps in `catalogs/onboarding_profiles.json`, `catalogs/onboarding_presets.json`, `src/mprovenAI/harness/onboarding.py`, `adapters/contracts.py` (`EnvSecretResolver`, `build_guided_secret_ref`, `validate_secret_ref_setup`, `validate_model_onboarding_bundle`), `adapters/secrets.py` (`BitwardenSecretResolver`, `OsKeyringSecretResolver`, `list_secret_backend_options`, `build_default_secret_resolver_registry`), `adapters/onboarding.py` (`assess_ollama_readiness`, `build_end_user_setup_walkthrough`, `build_non_technical_onboarding_guide`, `verify_guided_secret_onboarding`, `verify_guided_model_onboarding`), and `adapters/transport.py` (`GenericCatalogModelAdapter.check_slot_onboarding_readiness`) to verify opaque `secret://` references, external store isolation, and optional dry-run resolution while keeping raw credentials outside Git, catalogs, logs, and telemetry.

**Check selection policy**:
The declarative `check_selection_policy` configuration inside the active `scoped-verification-checks` entry in `catalogs/skills.json` (validated against `catalogs/schemas/skills.json` and `catalogs/gates.json` by `skill_contracts_check` and evaluated dynamically by `select_verification_checks` and `run_gates.py`) that selects minimal, targeted, or full deterministic check sets based on change scope and harness profile to conserve tokens and context while escalating automatically to full verification on high-impact infrastructure, workflow, or schema changes.

**Onboarding presets catalog**:
The strict Draft 2020-12 schema-validated catalog (`catalogs/onboarding_presets.json`, validated by `catalogs/schemas/onboarding_presets.json` and protected under `long_term_foundation` in `catalogs/meta.json`) supplying plain-English guided presets and non-sensitive form templates (`local_ollama_model`, `local_openai_compatible_model`, `cloud_routed_model`, `scoped_inline_skill`, `reusable_cli_or_mcp_tool`, `guided_secret_reference`) rendered and validated by `src/mprovenAI/harness/onboarding.py` and `adapters/onboarding.py` while keeping raw secrets strictly outside Git, catalogs, and logs.

**Multi-tier delegation**:
Catalog-driven task routing (`delegation_tier` across `catalogs/models.json`, `catalogs/skills.json`, `catalogs/tools.json`, and `catalogs/schemas/goal_context.json`, paired with `when_delegation_tier`, `target_delegation_tiers`, and `delegation_policy` in `catalogs/routers.json`, `selected_delegation_tier` in `catalogs/schemas/rl_trajectory_record.json`, and `build_routed_step_handler` / `build_live_execution_handler` in `adapters/`) separating complex high-stakes reasoning workloads onto high-capability cloud or reasoning slots while delegating smaller routine microsteps onto fast local GPU/CPU or economical fallback slots with zero hardcoded model choices in Python.

**Roadmap prioritization policy**:
The declarative `prioritization_policy` and per-slice `priority_signals` contract in `catalogs/roadmap.json` and `catalogs/schemas/roadmap.json` evaluated dynamically by `score_roadmap_slice`, `rank_roadmap_slices`, and `select_next_roadmap_slice` in `src/mprovenAI/harness/runtime_policy.py` (focused helpers in `src/mprovenAI/harness/policy/`) and `catalog_hygiene.py` (and guarded by `roadmap_archiving_gate`) to rank open slices by weighted compounding leverage, unblock count, risk reduction, readiness, effort inverse, and dependency readiness while keeping deferred items separated until scale triggers fire.

**Catalog onboarding and retention gate**:
An active blocking **Deterministic gate** (`catalog_onboarding_and_retention_gate` in `catalogs/gates.json`, `src/mprovenAI/harness/catalog_hygiene.py`, and `run_gates.py`) auditing **Catalog registry** completeness, schema-map parity, unique entry IDs, long-term **Catalog retention class** protection against retirement, deterministic onboarding guards, and explicit split/curation metadata for oversized catalogs such as `tools.json` and `gates.json`.

**Roadmap archiving gate**:
An active blocking **Deterministic gate** (`roadmap_archiving_gate` in `catalogs/gates.json`, `src/mprovenAI/harness/catalog_hygiene.py`, and `run_gates.py`) enforcing declarative `archive_policy` separation between the lean forward **Roadmap catalog** (`catalogs/roadmap.json`) and the **Completed roadmap catalog** (`catalogs/roadmap_completed.json`), verifying strict Draft 2020-12 schema compliance, unique `slice_id` values across both stores, resolved cross-store dependencies, and recorded completed milestone provenance.

**Loop topology catalog**:
The strict Draft 2020-12 catalog (`catalogs/loop_topologies.json`, validated by `catalogs/schemas/loop_topologies.json`) defining selectable microstep loop topologies — positioning the classic 6-step loop (`deterministic_six_step`) alongside `read_only_five_step_review`, `telemetry_seven_step`, `human_gated_seven_step`, `adversarial_eight_step`, `crawling_audit_seven_step`, and `council_nine_step_arbitration` — plus optional `bounded_branching_policy` caps, loaded dynamically by `src/mprovenAI/harness/runtime_policy.py` (focused helpers in `src/mprovenAI/harness/policy/`) and `harness.py` while keeping locked core deterministic safety invariants intact.

**Bounded branching sub-loop**:
A catalog-capped parent and child microstep spawn (`src/mprovenAI/harness/loop/branching.py` and `branch_merge.py`, governed by `bounded_branching_policy` in `catalogs/loop_topologies.json`) carrying `parent_goal_id` and `spawn_reason`, enforcing `max_spawn_depth`, `max_parallel_subloops`, `max_branch_depth`, `max_branches_per_node`, and `max_total_subloops`, projecting each slice, running deterministic gate checks, merging verified file and Ledger deltas fail-closed on overlap, and rolling the parent step back atomically when a required branch fails verification or breaches a catalog bound. Adapter-layer routing (`adapters/pipeline_parts/branching.py`) binds each slice through `select_pipeline_route` with headroom-aware compute-cloud scoring, live admission leases, and distinct provider plus distinct canonical lineage spread.

**Lockfile check**:
An active deterministic verification step (`lockfile_check`) confirming `pyproject.toml` packaging metadata is valid and all core Python imports match stdlib or declared dependencies.

**Vulnerability and license check**:
A planned deterministic or automated check confirming dependencies match approved open-source licenses and known security advisories.

**Complexity cap**:
An active deterministic AST threshold (`complexity_cap`) limiting function structural complexity (`<= 10` McCabe) across core Python modules.

**Module boundary check**:
An active deterministic AST check (`module_boundary_check`) resolving absolute and relative imports to verify imports stay within approved layered package boundaries (`src/mprovenAI/projection/` pure with zero I/O or network stdlib imports, external adapters outside core).

**Strict type check**:
A static type check verifying type annotations and contracts across code modules.

**Secret scan**:
An active deterministic check (`secret_scan`) detecting cloud credentials, LLM provider API keys, private keys, and secrets across tracked files locally and via Gitleaks in CI ahead of commit or merge.

**Secret validity and metadata check**:
A planned check that verifies whether a detected credential is still active and surfaces metadata to prioritize critical leaks.

**Static security scan**:
An active deterministic AST code check (`static_security_scan`) identifying unsafe dynamic execution, deserialization, or shell patterns across core Python modules.

**Software composition analysis**:
A planned check that flags vulnerable open-source packages and restrictive licenses in dependencies.

**Container and IaC scan**:
A planned check that inspects Dockerfiles, Terraform, and Kubernetes manifests for misconfigurations and privilege escalations.

**Test coverage threshold**:
An active check (`test_coverage_threshold`) enforcing minimum automated test coverage (`>= 80%`) across `src/mprovenAI/` in CI.

**Unit and integration test suite**:
An active suite of fast isolated unit tests verified by CI on every push and pull request.

**End-to-end and smoke test**:
A planned check that validates critical user flows or multi-component pipelines in an ephemeral environment ahead of merge.

**Build and artifact verification**:
An active check (`build_and_artifact_verification`) confirming Python packages and tests compile cleanly via `python -m compileall -q src tests`.

**Protected path review rule**:
A planned review rule requiring designated owner approval for changes to workflows, configurations, or schemas.

**Signed commit check**:
A planned check requiring cryptographic commit signatures and an up-to-date branch ahead of merge.

**Linear history and PR metadata check**:
A planned check enforcing squash-or-rebase merges, conventional commit titles, and linked issue references.

**Deployment environment gate**:
A planned gate requiring manual approval or passing post-deploy health checks ahead of promotion from staging to production.

**Secondary automated review**:
An additional automated review check evaluating logical alignment and test completeness alongside deterministic gates.

**Structured card**:
A schema-validated, minimal payload (JSON or equivalent) presented to a model or human instead of a long open prompt. Used when a deterministic rule or user preference selects it. Output format is chosen from a configurable list rather than a fixed preference.

**Choice catalog**:
The historical umbrella concept for selectable options that has evolved into dedicated strict schema-validated granular catalogs under `catalogs/`. Legacy `catalogs/choice.json` was dismantled in Milestone 4 Step 4.

**Output formats catalog**:
The structured catalog of recipient-bound output formats (`state_of_union_card` for humans, `compact_ledger_delta` for machines, active fail-closed `audit_verdict`, plus planned `step_decision_card`, `rl_trajectory_record`, `execution_plan`, and `session_kickoff_card`), context tiers, schema references, and parser rules stored in `catalogs/output_formats.json` and validated by `catalogs/schemas/output_formats.json`.

**Input formats catalog**:
The structured catalog of selectable **Projection profile** configurations (`compact_phase_slice`, `minimal_ledger_slice`, `expanded_retry_slice`, `audit_review_slice`, `artifact_diff_slice`), serialization, retry-context hydration, list and token budgets, truncation strategies, and secret redaction policies stored in `catalogs/input_formats.json` and validated by `catalogs/schemas/input_formats.json`.

**Memory catalog**:
The structured catalog of external memory, companion roadblock queue, lightweight zero-Docker local scopes, and checkpoint backends (`disk_ledger_default`, `roadblock_jsonl_queue`, `ephemeral_run_scratchpad`, `artifact_pointer_store`, `local_markdown_knowledge`, `postgres_checkpoint_store`, `redis_ephemeral_cache`, `user_isolated_vector_store`) stored in `catalogs/memory.json` and validated by `catalogs/schemas/memory.json`.

**Telemetry catalog**:
The structured catalog of observability and RL trajectory export pipelines (`local_stdout_minimal`, `otel_langfuse_prod`, `otel_phoenix_eval`) stored in `catalogs/telemetry.json` and validated by `catalogs/schemas/telemetry.json`.

**Roles catalog**:
The structured catalog of stateless execution and review roles (`microstep_executor`, `adversarial_reviewer`, `gate_ratchet_auditor`, `crawling_auditor`, `strategic_advisor`, `orchestrator_router`, `implementation_planner`, `scoped_code_worker`, `structured_critic_checker`) stored in `catalogs/roles.json` and validated by `catalogs/schemas/roles.json`.

**Skills catalog**:
The sole single-source-of-truth catalog (`catalogs/skills.json`, validated by `catalogs/schemas/skills.json`) defining inline narrow **Core skills** and harness/step-scoped step, governance, and review **Skills** (with the legacy `skills/` directory retired), consulted dynamically by `src/mprovenAI/harness/skills.py`.

**Failure catalog**:
A growing list of known failure conditions (including active availability, reachability, timeout, and quota rules `model_unavailable`, `endpoint_unreachable`, `provider_timeout`, and `rate_limit_exceeded`) stored as structured data in `catalogs/failures.json` and validated by `catalogs/schemas/failures.json` so **Deterministic gates** and runtime handlers evaluate active rules, recovery actions, and RL penalties dynamically. `endpoint_unreachable` classifies connection-refused and offline local endpoints as transient faults outside dead-model quarantine.

**Secrets catalog**:
A lean catalog of abstract credential-store adapters (`bitwarden` preferred at `preference_rank: 1`, `os_keyring` and `local_env` fast paths at ranks 2–3, plus enterprise `openbao` and `infisical` at ranks 4–5) with declarative `preference_rank`, `recommended_tier`, and `recommended_use_case` stored in `catalogs/secrets.json` and validated by `catalogs/schemas/secrets.json` (with per-adapter setup steps centralized in `catalogs/onboarding_profiles.json`); actual secrets stay strictly outside public repositories.

**Tools catalog**:
The set of active and planned deterministic anti-drift, security, coverage, quality, contract, observability, identity, sandbox, and orchestration tools stored in `catalogs/tools.json` and validated by `catalogs/schemas/tools.json`.

**Gates catalog**:
The structured catalog of active and planned **Deterministic gates** stored in `catalogs/gates.json` and validated by `catalogs/schemas/gates.json`, defining each check's execution type, phase, blocking behavior, target scope, command template, workflow markers, RL penalty weight, failure action, and retry ceiling.

**Models catalog**:
The lean, ML-prepared catalog of selectable provider-agnostic model slots (`"planned"` or `"active"`), adapter types, transport headers and reachability probe paths (`api_path`, `health_paths`, `user_agent`, `default_headers`), context tiers, fallback chains, rate ceilings, RL priors, and sampling bounds stored in `catalogs/models.json` and validated strictly by `catalogs/schemas/models.json`, paired with normalized **Capability labels** in `catalogs/model_capabilities.json` and centralized onboarding metadata in `catalogs/onboarding_profiles.json`.

**Harnesses catalog**:
The structured catalog of harness execution variants (`dev`, `prod`, `ci_review`, `crawling_review`, `council_review`) pairing required `default_loop_topology_id` references into the **Loop topology catalog** with **Adaptive loop policy**, **Approval policy**, **RL tuning policy**, isolation bounds, and roadblock persistence modes stored in `catalogs/harnesses.json` and validated by `catalogs/schemas/harnesses.json`.

**Routers catalog**:
The structured catalog of deterministic-rules-first routers, optional **Coordination layer** proxies, `council_reducer`, and `contextual_bandit_router` stored in `catalogs/routers.json` and validated by `catalogs/schemas/routers.json`.

**Resilience catalog**:
The structured catalog of retry triggers, backoff curves, circuit breakers, escalation sequences (including active `deterministic_gate_block`, `schema_validation_retry`, and `model_fallback_escalation`), optional `compute_cloud_routing_policy` weights for **Headroom-aware routing**, idempotency rules, and RL penalties stored in `catalogs/resilience.json` and validated by `catalogs/schemas/resilience.json`.

**Catalog meta-description**:
The authoritative governance specification in `catalogs/meta.json` (validated by `catalogs/schemas/meta.json`) defining shared catalog conventions, **Schema maturity** levels, the **Catalog registry**, **Catalog retention class** durability tiers, entry onboarding requirements, and curation/split thresholds across `catalogs/*.json`.

**Principles catalog**:
A growing list of durable design principles stored as structured data in `catalogs/principles.json` and validated by `catalogs/schemas/principles.json`.

**Coordination layer**:
An optional external system (for example LiteLLM, LangGraph, or CrewAI) that the **Harness** may call for model routing, usage tracking, budget enforcement, or multi-step graphs. It is an entry in the **Routers catalog** (`catalogs/routers.json`), rather than a hardcoded dependency.

**Council**:
Running the same projected context against N models in parallel, then reducing their outputs with a deterministic rule. Used only after **Deterministic gates** have passed and only for high-leverage steps. Council members are assumed fallible; disagreement is expected and resolved by the reduction rule or escalated.

**High-stakes domain**:
A task the system has marked (via keyword list, skill, goal complexity, or user label) as requiring extra confirmation, adversarial review, or heavier compute.

**Crawling review**:
A background or on-change process that continuously looks for inconsistencies between the **Ledger**, **Deterministic gates**, catalogs, source-of-truth documents, and recent model outputs. It surfaces candidates for human or multi-model review rather than auto-applying changes.

## Relationships

- A **Harness** owns the step-by-step advance of the **Ledger** and invokes **Stateless agents** only when a gap cannot be crossed by existing **Deterministic gates**.
- Every harness inherits **Core skills**. Step skills are loaded selectively from `catalogs/skills.json`.
- Output format, input format, harness, model, router, resilience, memory, telemetry, role, tool, and gate selections are drawn from strict schema-validated catalogs under `catalogs/`.
- Every **Agent** invocation is driven by a **Skill** and receives only the output of a **Context projection**. Every agent produces a **Handoff**.
- All **Deterministic gates** run ahead of any model-based review and ahead of any Ledger commit.
- **User configuration** is isolated per user; the core system remains agnostic.
- **Dev harness** works on the system; **Prod harness** works in the system for end users.
- One harness produces one primary output.
- A **Coordination layer** is selected from the **Routers catalog** and remains optional for the core loop.
- Secrets and API keys live only in a user-specific external store referenced abstractly in the **Secrets catalog**.
- Permanent architectural decisions live in the owning domain catalog: the 6-step harness and disk **Ledger** in `catalogs/loop_topologies.json` and `catalogs/memory.json`, the pure `src/mprovenAI/projection/` boundary in `module_boundary_check`, and edge-only `secret://` resolution in the **Secrets catalog**.
- The **README reflection loop** runs outside the main **Harness** loop and refreshes `README.md` from authoritative catalogs via `catalogs/file_relationships.json`.
- The **Handoff presence gate** and **Domain-term check** run inside `src/mprovenAI/harness/run_gates.py`.

## Flagged ambiguities

- "Stateless system" was previously used to mean the entire product. Resolved: only the **Agents** are stateless; the **Harness** and **Ledger** hold state.
- **Harness** is the preferred term. Runner remains acceptable when referring specifically to the loop.
- Glossary compliance checks only domain terms that are being introduced as project-specific concepts; ordinary English words are left undefined.
- Positive framing is a core skill. Negative constraints are expressed as deterministic gates.
- `docs/architecture.md`, `GLOSSARY.md`, `catalogs/`, and GitHub Issues serve as the enduring source of truth.

**Same-commit source-of-truth check**:
A deterministic check in `src/mprovenAI/harness/run_gates.py` that flags a change introducing a new planned file or domain term when `docs/architecture.md`, `GLOSSARY.md`, or `catalogs/` is absent from the same change.

**Enterprise guardrail**:
A deterministic or operational control recorded in `catalogs/` that wraps agent behavior for security, reliability, observability, quality, or deployment, preferring open-source tools.

**File-relationship catalog**:
A strict schema-validated data file (`catalogs/file_relationships.json`) listing authoritative source files and the related targets that are candidates for reflection or verification when the source changes.

**PR metadata check**:
A deterministic check that flags a pull request title that is generic or a description that is missing a required section from the repository template.

**Templates catalog**:
A strict schema-validated data file (`catalogs/templates.json`) listing structured repository templates and modular prompt-assembly blocks (`role_preamble_block`, `skill_contract_block`, `audit_verdict_envelope_block`, `session_kickoff_brief_block`) for planning, execution, review, and operations.

**Projected prompt history check**:
A deterministic check that flags a projected agent prompt payload containing raw conversation history keys or text instead of a ledger-projected slice.

**Catalog-backed roadmap**:
The Milestone 4 operating model where enduring capabilities and planned enterprise guardrails live in strict JSON catalogs (`"status": "planned"`) while active backlog slicing lives in GitHub Issues.

**Roadmap catalog**:
The strict Draft 2020-12 schema-validated forward-looking slice plan stored in `catalogs/roadmap.json` and validated by `catalogs/schemas/roadmap.json`, pairing a declarative **Roadmap prioritization policy** with active (`in_progress`), `planned`, and `deferred` modular milestone slices, deliverables, dependencies, exit criteria, catalog impacts, and empirical adaptation hooks. `catalogs/roadmap.json` is the authoritative live list of open slices, and completed slices reside in the **Completed roadmap catalog**.

**Completed roadmap catalog**:
The strict Draft 2020-12 schema-validated historical archive stored as domain shards under `catalogs/roadmap_completed/` (canonical key `catalogs/roadmap_completed.json`) and validated by `catalogs/schemas/roadmap_completed.json` (protected under `long_term_foundation` in `catalogs/meta.json`), preserving completed milestone slices with merged pull request references and provenance metadata outside the forward **Roadmap catalog**. `catalogs/roadmap_completed.json` is the authoritative live list of archived slices, loaded through the generic folder-capable catalog loader.

**Prioritization**:
Ordering open items by compounding value so high-compound work (gates, catalogs, source of truth) precedes lower-compound work. Simple design-to-data items may be combined in one change.

**Handoff check**:
A deterministic check that flags a handoff document missing a required section or cold-start marker.

**Gate ratchet check**:
A deterministic check in `src/mprovenAI/harness/gates.py` (invoked via `src/mprovenAI/harness/run_gates.py` and the optional `gate_ratchet_review` harness stage) that validates a gap-crossing review record when a model crosses a gap beyond current **Deterministic gates**. A valid record captures `gap_description`, `decision` (`promote_to_gate` or `keep_model_only`), an affirmative stateless `rationale`, and when promoting to a gate, `target_gate`, `scope_files`, and passing **Gate-ratchet canary** shadow-mode verification ahead of blocking activation.

**Gate-ratchet canary**:
A strict Draft 2020-12 pass/fail fixture contract (`gate_ratchet_canaries` in `catalogs/eval_benchmarks.json`, `canary_suite` and `shadow_evaluation` in `catalogs/schemas/gate_ratchet_record.json`, and `ratchet_canary_policy` on `gate_ratchet_check` in `catalogs/gates/01_core_framing_and_contracts.json`) evaluated in non-blocking shadow mode by `src/mprovenAI/harness/gate_ratchet_canaries.py` and `adapters/eval_parts/gate_ratchet_rollout.py` (`python -m adapters.eval_sweep --gate-ratchet-canaries`). Every proposed deterministic gate runs against golden pass fixtures, fail fixtures, and clean `ADVANCED` golden trajectories ahead of blocking activation, holding promotion automatically in `gate_ratchet_check`, `adapters/promote_parts/one_change.py`, and `adapters/promote_parts/pr_boundary.py` whenever false-positive or false-negative rates exceed declared ceilings.

**Retired models catalog**:
The strict Draft 2020-12 tombstone catalog (`catalogs/models_retired.json`, validated by `catalogs/schemas/models_retired.json` and registered in `catalogs/meta.json`) recording minimal tombstones (`slot_id`, `provider`, `upstream_model`, `retired_reason`, `retired_at`, and optional `replacement_hint`) for deprecated or unavailable model slots kept outside active `catalogs/models/` routing while blocking re-discovery churn across ingestion, contract export, and model-health maintenance. Reappeared retired models remain outside active exploration recovery pools (reported under `skipped_retired_models`) until explicitly authorized via `--clear-retired-model` or `cleared_retired_models` in `ledger/explore_state.json`, and failing HTTP 404 or deprecated-model probes revoke clearance while recording a degraded cooldown.

**One-change auto-revert**:
The atomic single-diff experiment workflow (`adapters/promote_parts/one_change.py` and `adapters/dogfood_parts/one_change_guard.py`, re-exported via `adapters/promote.py`, `adapters/dogfood.py`, and `adapters/eval_sweep.py`) that snapshots workspace state ahead of applying one isolated change, runs deterministic gates, tests, golden trajectory checks, benchmark regression comparisons, and budget ceilings, automatically rolls the workspace back on any regression with zero catalog mutation, and appends a redacted JSONL audit entry under `ledger/one_change_audit.jsonl`.

**Skill-lift telemetry**:
The structured paired canary evaluation metrics (`adapters/eval_parts/canary_eval.py`, `adapters/eval_parts/skill_lift_flips.py`, `adapters/eval_parts/skill_lift_report.py`, persisted inside `rl_trajectory_record` and `ledger/routing_feedback.json`) measuring `defect_catch_rate`, `false_positive_rate`, `rubber_stamp_rate`, `skill_lift_delta`, failure taxonomy counts, `recommended_skill_bindings`, per-`(slot_id, skill_id, canary_base_id)` paired outcome flips (`flip_class` across `helped_catch_defect`, `helped_avoid_fp`, `hurt_false_positive`, `hurt_missed_defect`, `unchanged_pass`, and `unchanged_fail` with `latency_delta_ms` and `token_delta`), and cross-model top per-case regression summaries on the scoreboard so models that perform reliably once paired with specialist skill contracts receive targeted skill bindings and shared per-case regressions surface directly.

**Model outage watchlist**:
The atomic runtime tracking ledger (`ledger/model_watchlist.json`, overridable via `MPROVEN_MODEL_WATCHLIST_PATH` and isolated during unit tests; implemented in `adapters/onboarding_parts/model_watchlist.py` and `watchlist_probe.py`) for `temporarily_unavailable` models experiencing upstream 404, 502, 503, 504, or timeout outages. Backed-off re-probe intervals (`6h -> 24h -> 72h`) and bounded 8-token health probe limits load declaratively from `outage_watchlist_policy` in `catalogs/resilience.json`; successful probes graduate recovered models back to `candidate` automatically while reserving `catalogs/models_retired.json` strictly for permanent end-of-life tombstones.

**Capability-gated holding pen**:
The declarative `deferred_modality` lifecycle bucket (`modality_eval_harnesses` in `catalogs/onboarding_profiles.json` and `adapters/eval_parts/modality.py`) that parks healthy discovered non-chat models (`completions_fim`, `ner_extraction`, `embeddings`, `rerank`, `audio_stt`, `audio_tts`, `image_video`, `moderation`, `batch_endpoint`, `document_parsing`, `translation`) mapped to their `required_harness` with zero chat prompts and zero failure penalties, unlocking each modality automatically once its `required_harness` activates.

**Verifier bias calibration**:
The deterministic eval-sweep checks (`adapters/eval_parts/verifier_bias.py`, `adapters/eval_parts/verifier_bias_cli.py`, catalog thresholds in `catalogs/eval_benchmarks.json` `verifier_bias_policy`, CLI `python -m adapters.eval_sweep --verifier-bias`) defaulting cleanly to `ledger/eval_traces.jsonl` (overridable via `MPROVEN_EVAL_TRACE_PATH`, `--trajectory-input`, `--digest-only`, or `--trajectory-log`), normalizing `rl_trajectory_record` JSONL rows, and measuring position-swap flip rate, cross-provider sample coverage, verbosity skew, self-preference gap, and rubber-stamp approval rate so checker panels surface calibrated bias findings on the scoreboard.

**Silent-drift guard**:
The held-out regression guard (`adapters/eval_parts/silent_drift.py`, catalog thresholds in `catalogs/eval_benchmarks.json` `silent_drift_policy`) comparing rolling held-out pass rates and disagreement rates against saved redacted baselines under `ledger/eval_baselines/` and flagging silent capability drift when overall pass rate stays near the baseline while held-out quality drops.

**Eval analytics warehouse**:
The derived Kimball star-schema projection (`adapters/analytics_parts/`, CLI `python -m adapters.eval_sweep --project-analytics`) indexing append-only `ledger/eval_traces.jsonl` into a warehouse under `ledger/analytics/` (overridable via `MPROVEN_ANALYTICS_DB_PATH`). It enriches missing `provider` and fallback `upstream_model` values read-only from sharded `catalogs/models/` with fallback to `catalogs/models_retired.json` keyed by `slot_id`, keys SCD Type 2 `dim_models` continuity on `(slot_id, upstream_model)` with isolated reviewer identity hashing, scores canary `passed` flags from `skill_lift_telemetry` ground truth, keeps infrastructure, rate-limit, timeout, access-gate, and harness-fault rows on `v_infra_fault_counts` outside capability pass rates, matches `v_skill_lift_pairs` strictly on normalized `(slot_id, upstream_model, base_case_id)` roots, honors optional read-only `excluded_trace_windows` from `catalogs/telemetry.json`, records outlier-resistant P50 latency over passing capability trials plus separate `warm_runs`, `cold_load_runs`, `warm_p50_ms`, and `cold_load_p50_ms` in `v_model_behavior_dossier`, keeps narrow fact tables, cold `dim_payloads`, idempotent `event_hash` ingestion, secret/PII redaction ahead of writes, and versioned views `v_model_daily_drift`, `v_pass_consistency`, `v_skill_lift_pairs`, `v_model_behavior_dossier`, and `v_infra_fault_counts`. DuckDB plus partitioned Parquet export activate when `duckdb` is installed; otherwise a stdlib `sqlite3` backend shares the same ANSI SQL DDL. Projection runs stay outside `catalogs/` and leave catalogs unchanged.

**Income-reach reward loop**:
The catalog-bounded two-tier offline RL reward shaper and calibration workflow (`adapters/analytics_parts/income_reach.py`, `outcome_profiles.py`, `calibration_targets.py`, and `reward_loop.py`, governed by `income_reach_reward_policy` in `catalogs/telemetry.json` and `catalogs/routers.json`, `outcome_calibration_policy` in `catalogs/harnesses.json`, and `income_reach_reward` in `catalogs/schemas/rl_trajectory_record.json`, CLI `python -m adapters.eval_sweep --calibrate-rewards [--outcome-profile <name|off>] [--harness dev|prod]`). It reads `v_model_behavior_dossier`, `v_skill_lift_pairs`, and `v_model_daily_drift` from the **Eval analytics warehouse**, enforces `min_samples_for_calibration` on completed capability trials, excludes `unspecified` slots, deduplicates outcome aliases, applies declarative local versus cloud latency budgets, scores Eval Lab Tier-1 technical targets from pass rate and in-budget P50 latency so high-pass models move toward higher weights, honors `allow_outcome_profiles: false` on the **Dev harness**, runs in Tier-1 technical-only mode when an **Outcome profile** is `off` (Eval Lab `dev` default), blends optional Tier-2 domain-agnostic delayed outcome imports (`ledger/analytics/reach_outcomes.jsonl`, overridable via `MPROVEN_REACH_OUTCOMES_PATH`) inside hard catalog `min_reward`, `max_reward`, and `max_weight_delta` ceilings when a Work Mode (`prod`) profile is active, and writes redacted propensity and routing calibration snapshots to `ledger/analytics/reward_calibration.json` (overridable via `MPROVEN_REWARD_CALIBRATION_PATH`) strictly outside `catalogs/` with zero catalog mutation.

**Outcome profile**:
A declarative, domain-agnostic set of positive numeric Tier-2 outcome metric weights defined in `catalogs/telemetry.json` (`outcome_profiles`, such as `off`, `engineering_velocity`, and `creator_income_reach`) and governed per harness by `outcome_calibration_policy` in `catalogs/harnesses.json`. Eval Lab (`dev`) defaults to `off` for pure technical evaluation, while Work Mode (`prod`) lets end users toggle an optional outcome profile cleanly via `--outcome-profile <name|off>` or future UI controls without hardcoding domain-specific required keys in the core schema.

**Coverage-targeted eval scheduling**:
The warehouse-informed dynamic eval scheduler (`adapters/eval_parts/coverage.py`, `adapters/eval_parts/coverage_dimensions.py`, `adapters/eval_parts/discovery_allocation.py`, `adapters/eval_parts/format_cases.py`, `adapters/eval_parts/targeting.py`, `adapters/eval_parts/local_budget_slice.py`, `adapters/eval_parts/runtime_policy.py`, governed by `coverage_targeting_policy` and `eval_runtime_policy` in `catalogs/eval_benchmarks.json`, CLI `--targeting coverage|uniform`, `--explore-split auto`, `--include-formats`) that reads completed capability sample counts, pass rates, and skill-lift calibration status read-only across all six catalog dimensions (`models`, `roles`, `skills`, `tools`, `input_formats`, `output_formats`) from `ledger/analytics/` (falling back cleanly to `ledger/eval_traces.jsonl` or `ledger/routing_feedback.json`). In `coverage` mode (default when read-only eval history exists outside pinned `--slot`/`--variant` runs), it derives `discovery_share` dynamically from `untested_discovered_ratio` across open providers (tapering automatically as coverage matures while preserving explicit `A/B/C` splits as an opt-in manual override), ranks roles, skills, tools, input formats, and output formats least-sampled-first ahead of `--max-cases`, orders local model tags least-sampled-first inside dynamic wall-clock slices, interleaves zero-sample discovered challengers and zero-sample local tags at the front of pass 1, prioritizes weak or uncalibrated cells, benches already-proven high-sample strong items to light maintenance (`discovery_share`, `zero_sample_targets`, `benched_proven_items` surfaced on the scoreboard), and persists warm/cold VRAM latencies (`warm_p50_ms`, `cold_load_p50_ms`, `cold_load_overhead_ms`) and empirical per-`(slot, skill_id)` lift status for production routing (`effective_expected_latency_ms` in `adapters/model_check_parts/vram_routing.py` and `recommended_skills_for_slot` in `adapters/model_check_parts/feedback_routing.py`) with zero catalog mutation.

**Uncataloged policy cap gate**:
An active blocking AST and JSON **Deterministic gate** (`uncataloged_policy_cap_gate` in `catalogs/gates/02_security_and_boundaries.json`, `src/mprovenAI/harness/code_check_rules/policy_cap_gate.py`, and `run_gates.py`, enforcing the `dynamic_data_driven_decisions` principle in `catalogs/principles.json`) scanning `adapters/**/*.py` for module-level hardcoded numeric policy caps, split/ratio strings, and static routing preference literals (`*_CAP`, `*_CEILING`, `*_CONCURRENCY`, `*_COOLDOWN_SECONDS`, `*_TIMEOUT_SECONDS`, `*_RPM_*`, `*_RPD_*`, `*_SPLIT`, `*_RATIO`, `*_SHARE`, `*_THRESHOLD`, `*_LIMIT`, `*_BUDGET_SECONDS`, `*_PRIORITY`) and enforcing the **Static-knob ratchet** across `catalogs/resilience.json`, `catalogs/eval_benchmarks/*.json`, and `catalogs/routers.json` so pacing, discovery, routing, and runtime limits stay derived from live telemetry or distributions, or document explicit hard safety invariants.

**Static-knob ratchet**:
The blocking catalog-level ratchet check (`catalog_static_knob_ratchet_check` in `src/mprovenAI/harness/code_check_rules/policy_cap_gate.py`, configured declaratively by `static_knob_ratchet_policy` on `uncataloged_policy_cap_gate` in `catalogs/gates/02_security_and_boundaries.json` and validated by `catalogs/schemas/gates.json`) covering `catalogs/resilience.json`, `catalogs/eval_benchmarks/*.json`, and `catalogs/routers.json`. It records explicit hard safety invariants (spend/cost ceilings, wall-clock/iteration and subprocess/probe hard stops) alongside a strict baseline count and allowlist of existing grandfathered static numeric keys, failing closed whenever a new PR introduces an unapproved numeric routing, cooldown, or timeout threshold key (`*_seconds`, `*_ms`, `*_threshold`, `*_cap`, `*_streak`, `*_multiplier`, `*_margin`, `*_floor`, `*_ceiling`) without removing an equal-or-greater count of grandfathered knobs or documenting a hard safety bound.

**Public snapshot**:
A compact, sanitized, schema-validated status and verified-evaluation export (`docs/public_snapshot.json`, governed by strict Draft 2020-12 `catalogs/schemas/public_snapshot.json` and blocking `public_snapshot_schema_check`, generated read-only by `adapters/eval_parts/public_snapshot.py` via `python -m adapters.eval_sweep --export-public-snapshot`) summarizing live dynamic catalog counts, CI guardrail totals, and local eval metrics while failing closed on any local filesystem path, Google Drive identifier, secret token, or PII hit ahead of atomic export.

**Telemetry admission gate**:
The unified read-before-dispatch admission controller (`TelemetryAdmissionController` in `adapters/quota_parts/admission.py` with `admission_policy.py`, `admission_state.py`, `admission_types.py`, `cooldown_decay.py`, `rolling_window.py`, and eval bridges `adapters/eval_parts/admission_gate.py` and `adapters/eval_parts/timeout_backoff.py`, governed declaratively by `admission_policy` in `catalogs/resilience.json`) combining live Ollama `/api/ps` VRAM residency, latest HTTP rate-limit headers preserved on `AdapterTransportError.response_headers` (`retry-after`, remaining requests/tokens, reset timestamps, `quota_source`, keeping short provider resets below `daily_header_min_seconds` outside `daily_quota_cap` lockouts), active in-flight pool/host leases, and telemetry-seeded rolling window latency/timeout outcomes (`seed_from_telemetry` / `seed_slot_baseline` loaded read-only from `warehouse_signals` and `routing_feedback`). It enforces a hard pre-dispatch skip whenever any pool, key, or slot cooldown is active (`remaining_s > 0`) without burning trial budgets or counting skipped runs as executed trials, honors exact remaining live `quota_source: provider_header` waits from `retry-after` / `x-ratelimit-reset-*` headers, decays headerless `catalog_fallback` single-429 (`single_429_max_lockout_seconds`), multi-429 (`multi_429_max_lockout_seconds`), and persisted daily-cap (`daily_quota_reprobe_interval_seconds`) lockouts, and clears expired `header_reset_until` values (rendered non-destructively in `QuotaGovernor.status()` and persisted atomically in `inspect_admission_state`, clearing stale `header_reset_until` even when `consecutive_pressure > 0`) to admit bounded single-flight re-probes (`reprobe_max_in_flight`). On an isolated first timeout (`timeout_streak == 1`), it keeps slot lockout at `0.0` seconds, drops dynamic concurrency immediately via AIMD (`adaptive_concurrency` and per-slot `SlowLaneGate` serialization), and expands the next adaptive timeout up to `max_adaptive_timeout_seconds` clamped to remaining wall-clock budget; only when consecutive timeouts repeat (`streak >= timeout_backoff_min_streak` or rolling timeout rate breaches `timeout_rate_degrade_threshold` after concurrency reduction) does `compute_dynamic_timeout_backoff_seconds` apply latency-scaled exponential backoff capped by `max_timeout_backoff_seconds` followed by single-flight re-probing that resets the streak on clean completion. It isolates faults cleanly across variant (single-model 429/400/404 and HTTP 429 plan/billing exhaustion `(provider, upstream_model)` quarantine keeping sibling models open), pool/quota (`429`/`402` pacing preserving `quota_source`), and latency/timeout scopes while keeping `reward_signal = None` on excluded/skipped runs and transient upstream HTTP 5xx faults.

**SYS-001 end-to-end pipeline**:
The strictly dynamic, data-driven six-stage autonomous verification pipeline (`adapters/pipeline.py` with focused helpers in `adapters/pipeline_parts/routing.py`, `receipt.py`, and `runner.py`) executing `ingest -> gate -> route_admit -> execute_grade -> warehouse_feedback -> output` using live **Telemetry admission gate** state, declarative `task_class_sla_policy` budgets in `catalogs/harnesses.json`, **Canonical model lineage** diversity (`require_distinct_lineage`), and empirical **Eval analytics warehouse** and **Skill-lift telemetry** signals with zero static host preferences, validating golden trajectory contracts (`sys_001_pipeline_e2e_advanced`, `sys_001_pipeline_e2e_rollback_blocked`), preserving atomic rollback on unverified claims or checker blocks, packaging a PR-only preview receipt, and keeping `catalogs/` unmutated (`catalogs_mutated: False`).

**Bounded task-graph worktrees**:
The catalog-governed bounded DAG orchestration path (`src/mprovenAI/harness/loop/task_graph.py` and `task_graph_exec.py` paired with adapter worktree bridge `adapters/pipeline_parts/worktree_bridge.py` and wave runner `adapters/pipeline_parts/task_graph_runner.py`, governed declaratively by `task_graph_policy` in `catalogs/loop_topologies.json` and `task_graph_worktrees_enabled` in `catalogs/harnesses.json`) that validates acyclic dependency graphs, enforces disjoint `write_paths`, caps total nodes (`max_graph_nodes`), dependency depth (`max_graph_depth`), and wave concurrency (`max_parallel_nodes`), executes each node inside an isolated ephemeral Git worktree or sandboxed copy via `adapters/sandbox.py`, routes parallel wave nodes across distinct providers and canonical model lineages via `select_pipeline_route`, merges verified non-overlapping file and Ledger deltas atomically behind the human-approved single-PR boundary, rolls parent state back fail-closed on node failure or conflict, cleans up ephemeral worktrees unconditionally, and preserves `catalogs_mutated: False` on read-only runs.

**Curation cap-ratchet gate**:
An active blocking **Deterministic gate** (`curation_cap_ratchet_gate` in `catalogs/gates/03_catalog_and_roadmap_hygiene.json`, implemented in `src/mprovenAI/harness/code_check_rules/curation_cap_ratchet.py`, and wired via `run_gates.py`) enforcing declarative ceilings across `catalogs/meta.json` and `catalogs/gates/*.json`: operational catalog `max_recommended_lines <= 500`, explicit archive and structural catalog ceilings (such as `roadmap_completed.json <= 700`), `complexity_cap.max_file_lines <= 400`, empty `grandfathered_line_caps` and `grandfathered_catalog_line_caps` maps, and `static_knob_ratchet_policy.grandfathered_baseline_count <= 49`, failing closed whenever a pull request inflates caps instead of sharding or refactoring.

**Package-sprawl and doc-budget gate**:
An active blocking **Deterministic gate** (`package_sprawl_and_doc_budget_gate` in `catalogs/gates/03_catalog_and_roadmap_hygiene.json`, implemented in `src/mprovenAI/harness/code_check_rules/sprawl_and_doc_budget.py`, and wired via `run_gates.py`) guarding small-context models by enforcing `max_modules_per_package <= 15` for new subpackages under `src/` and `adapters/` (with non-increasing exact-count ratchet ceilings for existing flat `*_parts/` directories) alongside a bounded `<= 1800`-character single-line and single-paragraph budget across `docs/architecture.md` and `HANDOFF.md`.

**Provider quotas catalog**:
The strict Draft 2020-12 Git control-plane catalog (`catalogs/provider_quotas.json`, validated by `catalogs/schemas/provider_quotas.json`, registered as `curated_operational` in `catalogs/meta.json` and `catalogs/gates/03_catalog_and_roadmap_hygiene.json`) declaring `scarcity_policy`, `offline_drain_policy`, and per-provider quota rules (`tier`, `limit_scope` across `per_model`, `account_wide`, `hybrid`, and `unlimited`, `count_failed_requests_against_quota`, DST-aware `reset_timezone`, `account_windows`, `model_default_windows`, `model_overrides` with `aliases` and `free_tier_supported`, live `header_mapping`, and zero-token `live_status_probe` specs) so quota ceilings, resets, and isolation boundaries stay declarative outside Python code.

**Unified quota engine**:
The stdlib SQLite quota admission and accounting package (`adapters/quota_engine/`: `catalog.py`, `clock_resets.py`, `sqlite_store.py`, `classifier.py`, `probes.py`, `engine.py`, `drain_planner.py`, `report.py`, and `compat_bridge.py`) persisting `quota_windows_state`, `in_flight_leases`, and `offline_drain_sessions` atomically in WAL-mode `ledger/runtime_state.sqlite` (overridable via `MPROVEN_RUNTIME_STATE_DB_PATH`, isolated to memory under `unittest`, and guarded outside `catalogs/`). It evaluates DST-aware calendar resets (`America/Los_Angeles` PST/PDT, UTC midnight, UTC month), classifies HTTP 429/402 faults four ways (`short_window_exhausted` with `learned_429` limits, `long_window_exhausted` until calendar reset, `tier_unavailable`, and bounded `upstream_transient_burst`), isolates `per_model` siblings for concurrent multi-model execution while skipping whole providers strictly when `account_wide` windows exhaust, executes zero-token live quota probes (OpenRouter `GET /api/v1/key`), guards scarce-RPD models against synthetic probes while applying interactive reserve protection and smooth late-window utilization ramps, and powers `doctor --quota`.

**Offline drain mode**:
The sleep-window and idle-window quota utilization workflow (`adapters/quota_engine/drain_planner.py` and `drain_runner.py`, CLI `python -m adapters.cli drain`) planning and executing multi-wave concurrent expiring-quota-first cloud lanes and serialized continuous local GPU lanes across `--for DURATION`, `--until HH:MM`, or `--until-reset` windows in `calibrate`, `work`, or `mixed` modes. It drops daytime interactive reserve to `0%` strictly while active, holds freshly reset post-reset allowances untouched unless `--use-post-reset-budget` is passed, honors `--max-cost-usd`, `max_consecutive_infra_errors_per_model`, and the **Distinct model-family gate**, concludes cleanly ahead of the wake buffer (restoring interactive reserve automatically), triggers read-only `eval_warehouse.sqlite` projection on calibration runs, writes a redacted Morning Brief Markdown report under `ledger/drain_reports/`, and preserves `catalogs_mutated: False`.

**Provider quota control-plane gate**:
An active blocking pure-stdlib **Deterministic gate** (`provider_quota_control_plane_gate` in `catalogs/gates/03_catalog_and_roadmap_hygiene.json`, implemented in `src/mprovenAI/harness/catalog_hygiene_checks/quota_control_plane.py`, and wired via `catalog_hygiene.py` and `run_gates.py`) verifying that every active model's canonical provider in `catalogs/models/*.json` is declared in `catalogs/provider_quotas.json`, every `per_model` and `unlimited` model slot omits `quota_pool_key`, `account_windows` matches `limit_scope` (`[]` for `per_model`, non-empty for `account_wide`), and every `calendar_midnight_tz` window declares a valid IANA timezone resolvable via `ZoneInfo`.

**Canonical model slot naming gate**:
An active blocking pure-stdlib **Deterministic gate** (`canonical_model_slot_naming_gate` in `catalogs/gates/03_catalog_and_roadmap_hygiene.json`, implemented in `src/mprovenAI/harness/code_check_rules/canonical_model_naming.py`, and wired via `code_checks.py` and `run_gates.py`) enforcing canonical `<scope>_<provider>_<endpoint_model_slug>` naming on concrete model slots (`slot_kind: "concrete"`), explicit `slot_kind: "template"` on unset `upstream_model: null` placeholders, explicit `slot_kind: "meta_router"` on multi-model router endpoints (such as `cloud_openrouter_free_router`), and collision-free `legacy_slot_ids` aliases consumed by `build_legacy_slot_alias_map` across `adapters/analytics_parts/normalize.py`, `adapters/quota_parts/compute_cloud_signals.py`, `adapters/model_check_parts/routing_signals.py`, and `adapters/onboarding_parts/model_onboard_exclusions.py` for continuous historical telemetry lookups.
