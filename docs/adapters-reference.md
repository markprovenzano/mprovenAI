# Adapters Reference

Authoritative layer-by-layer reference for the isolated **Adapter boundary** package (`adapters/`). Every module under `adapters/` stays outside `src/mprovenAI/` (enforced by `module_boundary_check`) and exposes lazy PEP 562 re-exports in `adapters/__init__.py` so CLI entrypoints stay free of `runpy` warnings.

## Layer Ordering Overview

`adapter_layer_dag_gate` (`catalogs/gates/05_architecture_ratchets.json`) enforces one-way dependencies from Layer 0 up to Layer 7. Lower layers own pure contracts and transport, middle layers own quotas, model checks, and evaluation, and top layers own workflows, CLI dispatch, and offline verification.

## Layer 0 — Contracts & Secret Stores

| Layer | Package / Facade | Responsibility | Key Entrypoints / CLI |
| :--- | :--- | :--- | :--- |
| Layer 0 | `adapters/contracts.py` (`contract_parts/`) | Stdlib protocols (`ModelAdapter`, `SecretResolver`, `TelemetryExporter`), redacting `SecretValue` wrappers, `secret://` URI validation, companion map loaders, pure provider-key/lineage normalization (`lineage.py`), HTTP rate-limit header and secret scrubbing (`http_headers.py`), modality metadata classification (`modality_metadata.py`), and fallback/routed step-handler builders. | `build_routed_step_handler`, `build_fallback_step_handler`, `validate_secret_ref_setup`, `AdapterTransportError` |
| Layer 0 | `adapters/secrets.py` (`secret_parts/`) | Edge-only multi-backend secret resolution across Bitwarden CLI, OS Keyring, and ephemeral `local_env` governed declaratively by `catalogs/secrets.json` and `catalogs/onboarding_profiles/`. | `BitwardenSecretResolver`, `OsKeyringSecretResolver`, `build_default_secret_resolver_registry`, `offer_bitwarden_unlock` |

`BitwardenSecretResolver` invokes `bw` with `--nointeraction` and `DEVNULL` stdin while caching `SecretValue` instances in process memory. `offer_bitwarden_unlock` skips interactive `input()` under `unittest` while honoring injected `input_fn` callables.

## Layer 1 — HTTP Transport

| Layer | Package / Facade | Responsibility | Key Entrypoints / CLI |
| :--- | :--- | :--- | :--- |
| Layer 1 | `adapters/transport.py` (`transport_parts/`) | Stdlib HTTP **Generic transport adapter** driven strictly by `catalogs/models/`, handling URL normalization, `endpoint_secret_vars` interpolation, closed-loop outbound `max_tokens` clamping, multi-path health probes, and structured HTTP status classification. | `GenericCatalogModelAdapter`, `probe_endpoint_reachability`, `classify_http_status_error`, `resolve_probe_paths` |

`adapters/transport_parts/invoke_flow.py` clamps outbound `max_tokens` against learned SQLite OTPM/TPM ceilings before dispatch and scrubs interpolated secrets from errors, probes, logs, and caches.

## Layer 2 — Budgets, Quota Governor & Unified Quota Engine

| Layer | Package / Facade | Responsibility | Key Entrypoints / CLI |
| :--- | :--- | :--- | :--- |
| Layer 2 | `adapters/budget.py` (`budget_parts/`) | Per-cycle iteration, retry, wall-clock, latency, token, USD spend, and consecutive-failure caps with structured `budget_halt` telemetry. | `resolve_cycle_budget`, `CycleBudgetTracker` |
| Layer 2 | `adapters/quota.py` (`quota_parts/`) | Thin in-memory AIMD **Quota governor**, **Telemetry admission gate** (`admission.py`), rolling timeout backoff, **Compute cloud bench**, and **Headroom-aware routing**. | `run_governed_http`, `TelemetryAdmissionController`, `build_provider_model_bench`, `rank_slots_with_compute_cloud` |
| Layer 2 | `adapters/quota_engine/` | Pure-stdlib **Unified quota engine** backed by WAL-mode `ledger/runtime_state.sqlite` as the sole persistent authority for cloud quota windows, DST-aware calendar resets, 4-way 429/402 classification, scarcity reserves, and zero-token probes. | `shared_quota_engine`, `UnifiedQuotaEngine`, `UnifiedQuotaEngine.is_tier_unavailable`, `UnifiedQuotaEngine.clear_provider_tier_unavailable`, `python -m adapters.cli doctor --quota` |

`ledger/runtime_state.sqlite` isolates to `:memory:` under `unittest` and retires legacy `ledger/quota_state.json` cooldown writes.

## Layer 3 — Model Check & Structured Verdicts

| Layer | Package / Facade | Responsibility | Key Entrypoints / CLI |
| :--- | :--- | :--- | :--- |
| Layer 3 | `adapters/model_check.py` (`model_check_parts/`) | Read-only single-slot, Drafter+Checker, and unified Drafter-Checker-Gate execution across 19 cohesive modules (`verdict.py`, `fault_attribution.py`, `reports.py`, `telemetry.py`, `routing.py`, `reviewer_routing.py`, `reviewer_diversity.py`, `prompt_assembly.py`, `gate_loop.py`, `runner.py`, `cli.py`, and PEP 562 `__init__.py`) with fail-closed **Audit verdict** validation and repair, **Distinct model-family gate** diversity, fault attribution, VRAM-aware feedback routing (`estimate_vram_eviction_penalty_ms`), skill injection, and JSONL trajectory logging. | `run_model_check`, `run_drafter_and_checker`, `run_drafter_checker_gate_loop`, `validate_audit_verdict`, `python -m adapters.model_check` |

`adapters/contract_parts/lineage.py` (Layer 0) and `adapters/model_check_parts/reviewer_diversity.py` enforce distinct canonical provider and distinct **Canonical model family** ahead of checker invocation unless `--allow-same-family` is passed. `adapters/model_check_parts/routing.py` owns pure Layer 3 VRAM eviction estimation imported downward by Layer 4 `adapters/eval_parts/scoring/checker_scoring.py`.

## Layer 4 — Evaluation Sweeps & Analytics Warehouse

| Layer | Package / Facade | Responsibility | Key Entrypoints / CLI |
| :--- | :--- | :--- | :--- |
| Layer 4 | `adapters/eval_sweep.py` (`eval_parts/`: `benchmarks/`, `canaries/`, `scheduling/`, `execution/`, `faults/`, `scoring/`, `cli.py`) | Async multi-slot evaluation sweeps across six nested bounded subpackages (`<= 10` modules each, behind PEP 562 `eval_parts/__init__.py`) covering VRAM-safe local serialization, **Coverage-targeted eval scheduling**, Layer 2 zero-token **Golden eval benchmark** graders, **Golden trajectory** checks, **Gate-ratchet canary** verification, **Verifier bias calibration**, **Silent-drift guard**, **Skill-lift telemetry**, **FinOps Pareto frontier**, root-cause failure taxonomy, modality deferral (`execution/modality.py` consuming Layer 0 `contract_parts/modality_metadata.py`), and **Public snapshot** export. | `run_eval_sweep`, `evaluate_golden_trajectory_suite`, `format_actionable_scoreboard`, `python -m adapters.eval_sweep` |
| Layer 4 | `adapters/analytics_parts/` | Kimball star-schema **Eval analytics warehouse** (`ledger/analytics/eval_warehouse.sqlite` plus optional DuckDB/Parquet) projecting quality-truth pass flags, SCD Type 2 model dossiers, and the catalog-bounded **Income-reach reward loop**. | `project_eval_analytics`, `calibrate_income_reach_rewards`, `python -m adapters.eval_sweep --project-analytics` |

`adapters/eval_parts/faults/failure_reasons.py` separates concrete root-cause failure labels (`connection_refused`, `request_timeout`, `http_404_not_found`, `billing_tier_unavailable`, `auth_error`, `rubric_failed`) and scopes `[RATE_LIMITED]` metadata strictly to rate-limit details.

`adapters/analytics_parts/` scores `passed` strictly from verified benchmark, canary, and gate truth rather than HTTP 200 status, self-healing stale flags idempotently on re-projection with `catalogs_mutated=False`.

## Layer 5 — Onboarding, Sandboxing, Dogfood, Ingestion, Promotion & Scouts

| Layer | Package / Facade | Responsibility | Key Entrypoints / CLI |
| :--- | :--- | :--- | :--- |
| Layer 5 | `adapters/onboarding.py` (`onboarding_parts/`) | Ollama and local runtime discovery (`/api/ps` VRAM probes), redacted runtime doctor, 24h cloud `/models` discovery cache, **Model outage watchlist**, **Model-health maintenance**, **Local roster hygiene**, and **Warehouse model self-graduation** with 3NF companion overflow sharding. | `run_runtime_doctor`, `run_guided_setup`, `maintain_model_slots`, `onboard_models_from_warehouse`, `python -m adapters.cli onboard-model` |
| Layer 5 | `adapters/sandbox.py` (`sandbox_parts/`, `sandbox_parts/ast_tools/`) | Workspace-confined subprocess execution (`shell=False`, argv allowlists, symlink/path confinement, env scrubbing, prompt-injection scanning), catalog tool dispatch, and read-only confined **AST repo map** and **Symbol-scoped context slicing** wrappers. | `run_sandboxed_command`, `dispatch_catalog_tool`, `build_workspace_ast_repo_map`, `read_workspace_symbol`, `scan_untrusted_output` |
| Layer 5 | `adapters/dogfood.py` (`dogfood_parts/`) | Headless catalog-driven builder loop with whole-line surgical `replace` patching, atomic rollback, zero-token **Claim verification**, sandboxed tool receipts, and cross-model diff review. | `run_dogfood_builder_loop`, `verify_execution_claims`, `apply_patch_set`, `python -m adapters.dogfood` |
| Layer 5 | `adapters/ingest.py` (`ingest_parts/`) | Source-agnostic `"planned"` candidate ingestion with prompt-injection/secret sanitization, near-duplicate gating, 3NF companion synthesis, atomic shard writes, and **Ingestion contract** export/sync. | `ingest_candidate_batch`, `render_ingestion_contract`, `python -m adapters.ingest` |
| Layer 5 | `adapters/triage_parts/` | **Idea triage** classifying local notes and Google Doc hopper items into staged `"planned"` batches tracked in `ledger/triage_ledger.json`, with `--publish` PR handoff and hopper card cleanup. | `run_triage`, `publish_ready_batch`, `python -m adapters.cli triage` |
| Layer 5 | `adapters/promote.py` (`promote_parts/`) | **One-change auto-revert** experiment snapshots, eval scorecard diffs, and the human-approved feature-branch PR boundary. | `run_one_change_experiment`, `generate_scorecard_diff`, `promote_via_pr_boundary` |
| Layer 5 | `adapters/trending_model_scout.py`, `adapters/oss_scout.py` (`oss_scout_parts/`) | Strictly read-only **Trending model scout** (Hugging Face, Ollama Library, OpenRouter VRAM-fit ranking) and **OSS pattern scout** (SPDX license and injection/secret safety assessment). | `discover_trending_models`, `scout_oss_patterns`, `python -m adapters.cli discover-trending`, `python -m adapters.cli scout-oss` |

Warehouse model self-graduation derives canonical `<scope>_<provider>_<endpoint_model_slug>` IDs, computes exact post-append line/entry counts to spill overflow shards cleanly within `<= 500` lines, regenerates `docs/INGESTION_CONTRACT.md`, and rolls back atomically on any gate hit.

## Layer 6 — Drain, Pipeline & Unified CLI

| Layer | Package / Facade | Responsibility | Key Entrypoints / CLI |
| :--- | :--- | :--- | :--- |
| Layer 6 | `adapters/drain/` (`planning/`, `execution/`, `reporting/`, `helpers.py`) | **Offline drain mode** nested subpackage executing expiring-quota-first cloud waves and warm-block local GPU lanes with `DrainOutcome(StrEnum)`, activation bootstrap, reset-proportional pacing, cooperative cutoffs, CLI parser/dispatch (`reporting/cli.py`), and Morning Brief reports. | `build_drain_plan`, `run_drain_session`, `execute_drain_waves`, `SessionBudgetLedger`, `add_drain_parser`, `handle_drain`, `python -m adapters.cli drain` |
| Layer 6 | `adapters/pipeline.py` (`pipeline_parts/`) | Dynamic six-stage **SYS-001 end-to-end pipeline**, **Bounded branching sub-loop** routing, and ephemeral **Bounded task-graph worktrees** wave execution behind the human-approved PR boundary. | `run_e2e_pipeline`, `select_pipeline_route`, `run_task_graph_in_worktrees` |
| Layer 6 | `adapters/cli.py` | Thin **Unified CLI** facade dispatching all operator verbs (`doctor`, `check`, `drain`, `ingest`, `build`, `maintain`, `onboard-model`, `discover-trending`, `scout-oss`, `triage`) with dry-run defaults and Bitwarden unlock handoff. | `python -m adapters.cli <verb>` |

In `adapters/drain/`, `DrainOutcome` (`execution/outcomes.py`) enforces exhaustive `match` handling via `typing.assert_never` across budget settling and wave accounting, while `planning/planner.py` refreshes expired SQLite windows ahead of Wave 1 and Wave 2 planning, excludes `tier_unavailable`, `paused`, and actively blocked windows at plan time, and excludes zero-HTTP cooling skips from `trials_recorded`.

## Layer 7 — Offline Runtime Invariants

| Layer | Package / Facade | Responsibility | Key Entrypoints / CLI |
| :--- | :--- | :--- | :--- |
| Layer 7 | `adapters/runtime_invariants/` | Five offline, zero-network, `:memory:` SQLite behavioral checks mocking only external I/O edges to power the blocking `adapter_runtime_invariants_gate` via isolated subprocess execution. | `run_adapter_runtime_invariants`, `python -m adapters.runtime_invariants` |

Every check in `adapters/runtime_invariants/` runs in isolated temp directories with synthetic `synth_*` fixtures and executes end-to-end in under two seconds with zero mutations to `catalogs/`.
