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

- `src/mprovenAI/harness/`: **Harness** loop (`harness.py`), runtime catalog gate, approval, resilience, roadblock persistence, and trajectory evaluator (`runtime_policy.py`), catalog-driven model/handler router with quota degradation and **Shadow evaluation** (`routing.py`), **Deterministic gates** (`gates.py`, `code_checks.py`, `run_gates.py`), strict JSON Schema validator (`validate.py`), catalog-driven skill resolver (`skills.py`), **README reflection loop** (`reflect_readme.py`), and built-in deterministic handlers (`handlers/init.py`).
- `src/mprovenAI/projection/`: pure **Context projection** (`project.py`) accepting skill metadata (`skill_names`, `skill_loader`), caller-supplied **Projection profile** configs from `catalogs/input_formats.json` (`input_format`), bounded `retry_context`, and text `redactor` callables solely through explicit interfaces with zero imports from `mprovenAI.harness`, `skills`, `adapters`, relative boundary escapes, or I/O and network stdlib modules.
- `catalogs/` & `catalogs/schemas/`: single source of truth for all active and `"planned"` capabilities plus centralized Draft 2020-12 JSON schemas (including `catalogs/schemas/ledger.json`, `catalogs/schemas/step_decision.json`, `catalogs/schemas/compact_ledger_delta.json`, `catalogs/schemas/rl_trajectory_record.json`, `catalogs/schemas/goal_context.json`, `catalogs/schemas/usage_snapshot.json`, `catalogs/schemas/roadblock_record.json`, and `catalogs/schemas/gate_ratchet_record.json`) tagged with **Schema maturity** (`"stable"` or `"provisional"`).
- `skills/` & `skills/core/`: living markdown **Skill** contracts inherited or selected dynamically from `catalogs/skills.json`.
- `docs/` & `docs/adr/`: enduring architecture specification and numbered **ADR** files.
- `tests/`: deterministic unit, replay, schema, boundary, and adaptive-loop verification suite.
- `adapters/` (planned): optional **Coordination layer**, secrets, model, and external-injection adapters strictly isolated outside core imports and enforced by the active **Module boundary check**.

## Dynamic Adaptive Harness Loop & RL Readiness

`src/mprovenAI/harness/harness.py` dynamically resolves the active profile from `catalogs/harnesses.json` (`load_harnesses_catalog`, `resolve_harness_profile`) and adapts both execution stages and iteration bounds to the active goal (`build_execution_sequence`, `resolve_effective_max_iterations`). Missing or malformed catalog configurations fail closed with a structured `blocked` outcome while preserving the disk **Ledger** intact.

### Registered Execution Stages

Profiles compose ordered sequences from ten registered stages:

1. `load_state` (core): reconstruct active state solely from the local **Ledger** file (`load_state`).
2. `project_context` (core): resolve and validate step **Skill** contracts dynamically via `catalogs/skills.json` through `src/mprovenAI/harness/skills.py`, select the active **Projection profile** from `catalogs/input_formats.json`, build a fresh whitelisted slice and deterministic prompt via pure **Context projection** (`src/mprovenAI/projection/project.py`), and evaluate catalog-driven routing and optional **Shadow evaluation** (`src/mprovenAI/harness/routing.py`) against `catalogs/models.json`, `catalogs/routers.json`, **Goal context**, and **Usage snapshot**.
3. `pre_call_gates` (core): run locked zero-token **Deterministic gates** plus active `pre_call` rules loaded dynamically from `catalogs/gates.json` (filtered by `applies_to_harnesses` and `gate_type`) and applicable **Failure catalog** safeguards from `catalogs/failures.json`, verifying projected payload keys and rendered context satisfy history-isolation, positive-framing, stateless-drift, and catalog rules.
4. `invoke_handler` (core): pass only the projected slice (plus deterministic retry error context on bounded retries) to an injectable `StepHandler` callable (defaulting to the deterministic stub `src/mprovenAI/harness/handlers/init.py`).
5. `adversarial_review` (optional expansion): run an adversarial challenge check (`adversarial_reviewer` callback or baseline check) under the disagreeable-harness pattern ahead of final validation, capturing a **Roadblock record** whenever disagreement surfaces.
6. `post_call_gates` (core): validate the candidate delta against `catalogs/schemas/step_decision.json` via `src/mprovenAI/harness/validate.py`, execute active `post_call` rules from `catalogs/gates.json` and **Failure catalog** safeguards from `catalogs/failures.json`, update `attempt_counts` durably, merge deduplicated bounded compact summaries into `ledger["roadblocks"]`, and validate the resulting **Ledger** snapshot against `catalogs/schemas/ledger.json`.
7. `gate_ratchet_review` (optional expansion): evaluate a gap-crossing review record via `evaluate_gate_ratchet` to decide whether a model-resolved rule promotes into a zero-token **Deterministic gate**.
8. `human_approval_gate` (optional expansion): require explicit approval via `approval_callback` whenever catalog-driven **Approval policy** evaluation (`mode`, `trigger_conditions`, `require_human_approval`, and `complexity`) activates confirmation ahead of committing.
9. `commit_state` (contractible): write the updated **Ledger** atomically via temporary file replacement so mid-step interruptions preserve the last committed state for clean replay.
10. `emit_telemetry` (optional expansion): emit a compact, schema-valid **RL trajectory record** (`catalogs/schemas/rl_trajectory_record.json`, carrying `phase_before`, `phase_after`, `status`, `reward_signal`, `goal_complexity`, and provisional RL fields) across passing (`committed`, `reviewed`) and `blocked` outcomes using catalog gate, failure, and resilience penalty weights.

### Goal-Driven Expansion, Contraction, Resilience & Roadblock Loop

Each harness profile declares an **Adaptive loop policy** (`adaptive_loop_policy`), a catalog-driven **Approval policy** (`approval_policy` with modes `none`, `on_mutation`, `on_high_stakes`, or `always`, declarative `trigger_conditions`, and `approver_role` evaluated purely from catalog data with zero hardcoded harness-name branches), a default resilience policy in `catalogs/resilience.json`, and an **RL tuning policy** (`rl_tuning`):

- Fail-closed loop bounds: omitting `adaptive_loop_policy` disables stage expansion, stage contraction, and iteration scaling by default; `resolve_effective_max_iterations` scales iteration ceilings strictly when `allow_iteration_scaling` is `true` within `[min_iterations, max_iterations_cap]`.
- Stage expansion: complex or `high_stakes` goals (or explicit flags `require_adversarial_review`, `require_gate_ratchet`, `record_trajectory`) dynamically insert permitted optional stages in canonical invariant-preserving order; **Approval policy** evaluation declaratively inserts `human_approval_gate` whenever `mode`, `trigger_conditions`, `complexity`, or `require_human_approval` match.
- Stage contraction: `minimal` or `read_only` goals dynamically drop permitted contractible stages (such as `commit_state` for read-only reviews or optional telemetry/review stages) while keeping locked core stages and active approval gates intact.
- Durable progression & bounded resilience retries: `run_loop` follows validated `delta["next_step"]` transitions, updates `attempt_counts` durably on every committed microstep, and runs bounded retries governed by `catalogs/resilience.json` (`max_retries`, `retry_triggers`, `inject_error_trace`, `expand_context_on_retry`, `circuit_breaker_threshold`) halting cleanly when circuit breakers trip.
- Automated roadblock capture & selectable persistence: whenever gates block, adversarial review surfaces disagreement, human approval declines, or a resilience circuit breaker trips, the **Harness** builds a redacted, schema-valid **Roadblock record** (`catalogs/schemas/roadblock_record.json`), invokes any supplied `roadblock_callback`, and persists outcomes according to the catalog-selected **Roadblock persistence policy** (`ledger_embedded`, `companion_jsonl`, `dual_ledger_and_jsonl`, or `callback_only` in `catalogs/harnesses.json`, paired with `roadblock_jsonl_queue` in `catalogs/memory.json`) while keeping the disk **Ledger** intact on blocked steps.
- Catalog-driven routing & shadow evaluation: `src/mprovenAI/harness/routing.py` scores candidate slots from `catalogs/models.json` and `catalogs/routers.json` over capabilities, `context_tier`, `privacy_tier`, latency/cost bounds, per-slot usage health/cooldowns, acyclic `fallback_chain` traversal, and `quota_degradation_policy` with zero hardcoded model or router identifiers in Python, emitting counterfactual **Shadow evaluation** propensity scores inside `rl_trajectory_record` alongside active `input_format_id` and `roadblock_persistence_mode` selections.
- Locked safety invariants: `_check_ordering_constraints` guarantees that `load_state -> project_context -> pre_call_gates -> invoke_handler -> post_call_gates` remain locked and ordered ahead of any commit; future hardened ML/RL policy loops (`shadow_eval`, `offline_bandit`, `online_constrained_rl`) tune only within catalog-declared bounds using deterministic catalog-weighted scalar reward trajectories (`compute_step_reward`).

### Harness Profiles

- **Dev harness** (`dev`, active default): adaptive local workspace loop supporting expansion and contraction across development tasks.
- **Prod harness** (`prod`, planned): isolated compute loop with mandatory `human_approval_gate` and zero contraction of safety stages.
- Review harness (`ci_review`, planned): read-only GitHub review loop omitting `commit_state`.
- Crawling harness (`crawling_review`, planned): read-only **Crawling review** loop scanning catalogs, gates, and Ledger history for drift.
- Council harness (`council_review`, planned): high-stakes multi-model **Council** review loop combining `adversarial_review`, `gate_ratchet_review`, and `human_approval_gate`.

## Stateless Agents, Core Skills & Disk Ledger

- Every **Harness** and **Agent** inherits the seven living **Core skills** under `skills/core/` (`compact-handoff.md`, `glossary-compliance.md`, `one-primary-output.md`, `positive-framing.md`, `scope-to-projected-slice.md`, `source-of-truth-alignment.md`, `surface-disagreement.md`), loaded automatically through root `AGENTS.md` and cataloged in `catalogs/skills.json`.
- The **Ledger** on disk (`ledger/current.json`, gitignored runtime artifact) records `phase`, `open_questions`, `artifacts`, `attempt_counts`, and `audit_log` conforming to `catalogs/schemas/ledger.json`, while companion JSONL roadblock queues (`ledger/*.jsonl`, gitignored runtime logs) capture detailed redacted **Roadblock record** lines whenever `companion_jsonl` or `dual_ledger_and_jsonl` mode is active.
- Only the **Harness** commits to the **Ledger** after `post_call_gates` (and any configured `human_approval_gate`) pass; blocked deltas preserve the committed **Ledger** intact.
- The **README reflection loop** (`src/mprovenAI/harness/reflect_readme.py`) runs outside the main harness loop, reading `catalogs/file_relationships.json` to keep `README.md` synchronized with live catalog state.

## Deterministic Gates, Local Hooks & CI

Zero-token checks verify code, schemas, catalogs, skills, security, and workflows ahead of commit and merge:

- Shared catalog-driven gate runner: `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates` loads every `"active"` entry from `catalogs/gates.json` and `catalogs/failures.json`, supporting `regex_exclusion`, `schema_validation`, `python_check`, `cli_tool`, and `ci_policy` gate types.
- Active quality, security, and governance gates include: `negative_framing_detector`, `stateful_drift_detector`, `structural_validator`, `handoff_presence_gate`, `anti_hardcoding_gate`, `domain_term_check`, `conversation_history_check`, `projected_prompt_history_check`, `source_of_truth_drift_check`, `same_commit_source_of_truth_check`, `pr_metadata_check`, `handoff_check`, `skill_contracts_check`, `catalog_integrity_check`, `failure_mode_safeguard_check`, `output_format_selection_check`, `multi_user_agnostic_check`, `agnostic_tooling_check`, `disagreeable_harness_check`, `disagreeable_crawl_check`, `multi_source_pipeline_check`, `gate_ratchet_check`, `ci_workflow_guardrail_check`, `secret_scan` (deterministic local scanner covering cloud, repository, LLM provider API keys, and private keys + Gitleaks), `lockfile_check` (`pyproject.toml` + stdlib/declared dependency verification), `complexity_cap` (AST McCabe `<= 10`), `module_boundary_check` (AST layered boundary check resolving absolute and relative imports plus I/O and network stdlib isolation in `projection/`), `static_security_scan` (AST unsafe call scanner), `build_and_artifact_verification` (`compileall`), `adr_presence_check`, `dev_preflight_check` (non-blocking local `.venv`, `pre-commit`, and `PYTHONUTF8`/`PYTHONPATH` advisory check), `unit_and_integration_test_suite`, `test_coverage_threshold` (`coverage --fail-under=80`), and `codecov_coverage_upload`.
- CI workflow (`.github/workflows/gates.yml`) stays a thin runner executing `gitleaks/gitleaks-action@v2`, `python -m mprovenAI.harness.run_gates`, `coverage run -m unittest discover -s tests -v` (`--fail-under=80`), and `codecov/codecov-action@v5`, while `ci_workflow_guardrail_check` guards against duplicating business-logic checks inside YAML.
- Local hooks (`.pre-commit-config.yaml`) run `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, and the full `deterministic-gates` suite on every commit.
- Gate rollout rule: every new gate starts scoped to verified targets, existing source-of-truth files pass ahead of CI enforcement, and any exception records an exact target identifier and rationale in the same change.

## Catalogs as Data

Every selectable capability and planned enterprise guardrail lives as strict Draft 2020-12 schema-validated JSON under `catalogs/` (with matching schemas in `catalogs/schemas/` verified by `catalog_integrity_check`):

- `catalogs/gates.json` (**Gates catalog**): active and planned **Deterministic gates** with `execution_phase`, `tool_id`, `rl_penalty_weight`, and `required_workflow_markers`.
- `catalogs/tools.json` (**Tools catalog**): active and planned open-source tools across linting, typing, dead-code, dependencies, secret scanning, coverage, evaluation, tracing, routing, identity, sandboxing, queues, and PII redaction.
- `catalogs/harnesses.json` (**Harnesses catalog**): `dev`, `prod`, `ci_review`, `crawling_review`, and `council_review` profiles with `adaptive_loop_policy`, catalog-driven `approval_policy`, selectable `default_input_format_id`, selectable **Roadblock persistence policy** (`roadblock_persistence_policy`), `system_mutation_allowed`, `tenant_isolation_mode`, `allowed_privacy_tiers`, `max_cost_usd_per_run`, and `rl_tuning`.
- `catalogs/models.json` (**Models catalog**): selectable provider-agnostic slots (`local_gpu_default`, `local_cpu_fast`, `coordination_routed_default`, `cloud_reasoning_high_stakes`, `cloud_long_context_synthesis`) carrying `adapter_type`, `context_tier`, `max_input_tokens`, `privacy_tier`, `rl_prior_weight`, provisional `capabilities`, `quota_policy`, `eval_priors`, `allowed_harness_types`, and `secret_ref`, validated strictly by `catalogs/schemas/models.json`.
- `catalogs/routers.json` (**Routers catalog**): active `deterministic_rule_router` plus planned `litellm`, `langgraph`, `crewai`, `council_reducer`, and `contextual_bandit_router` carrying provisional `context_tier_bounds`, `selection_rules`, `scoring_weights`, `quota_degradation_policy`, and shadow-eval `rl_policy` bounds.
- `catalogs/resilience.json` (**Resilience catalog**): active `deterministic_gate_block` plus planned retry, fallback, circuit-breaker, adversarial-escalation, and idempotent-checkpoint policies.
- `catalogs/failures.json` (**Failure catalog**): active and planned failure rules linked to resilience policies and RL penalties.
- `catalogs/skills.json` (**Skills catalog**): active core and step skills plus planned review/ratchet/crawling skills with context budgets and RL priority weights.
- `catalogs/output_formats.json` (**Output formats catalog**): hard-bound `state_of_union_card` and `compact_ledger_delta` plus planned `step_decision_card` and `rl_trajectory_record` (`catalogs/schemas/rl_trajectory_record.json`).
- `catalogs/input_formats.json` (**Input formats catalog**): active selectable **Projection profile** entries (`compact_phase_slice`, `minimal_ledger_slice`, `expanded_retry_slice`) plus planned `audit_review_slice`, declaring `allowed_ledger_fields`, `include_retry_context`, `max_list_items`, `max_context_tokens`, `truncation_policy`, and `rl_prior_weight`.
- `catalogs/memory.json` (**Memory catalog**): active `disk_ledger_default` and `roadblock_jsonl_queue` plus planned `postgres_checkpoint_store`, `redis_ephemeral_cache`, and `user_isolated_vector_store`.
- `catalogs/telemetry.json` (**Telemetry catalog**): active `local_stdout_minimal` plus planned `otel_langfuse_prod` and `otel_phoenix_eval`.
- `catalogs/roles.json` (**Roles catalog**): active `microstep_executor` plus planned `adversarial_reviewer`, `gate_ratchet_auditor`, and `crawling_auditor`.
- `catalogs/principles.json` (**Principles catalog**): twelve active enduring system principles linked to enforcing gates.
- `catalogs/secrets.json` (**Secrets catalog**): abstract secret-store adapters (`bitwarden`, `os_keyring`, `openbao`, `infisical`) keeping actual secrets outside public repositories.
- `catalogs/roadmap.json` (**Roadmap catalog**): modular milestone slice plan (Milestone 5 Slices 5.1–5.6) capturing deliverables, dependencies, exit criteria, catalog impacts, live-model activation gates, and empirical adaptation hooks.
- `catalogs/templates.json` (**Templates catalog**), `catalogs/file_relationships.json` (**File-relationship catalog**), and `catalogs/meta.json` (**Catalog meta-description**).

## Architecture Decision Records

Decisions meeting all three **ADR trigger criteria** (hard-to-reverse impact across modules or workflows, surprising behavior or scope, and a real trade-off across alternatives) are drafted under `docs/adr/` (`NNNN-slug.md`). A **Harness** or **Agent** may draft candidate ADR text; acceptance requires explicit human approval under the **ADR human gate**. Automated validation of ADR files and ADR-triggering change payloads runs actively via the **ADR presence check** (`adr_presence_check`).

## Future Roadmap & Enterprise Guardrails Governance

Future work is prioritized by compounding value via GitHub Issues (`markprovenzano/mprovenAI`), tracked as modular slices in `catalogs/roadmap.json` (**Roadmap catalog** — covering Milestone 5 Slices 5.1–5.6 from environment/guardrails through provisional RL/quota schemas, loop hardening, catalog-driven routing, ADR-gated `adapters/` isolation, and initial local-first live adapter activation), and backed by `"status": "planned"` catalog entries across five tracks:

1. Live Model & Coordination Adapters: activate provider-agnostic adapters (`ollama`, `litellm`, `openai_compatible`), `adapters/` package boundary, context-tier format branching, and live cost/latency estimates.
2. Multi-Agent Review & Ratchet Automation: activate **Council** arbitration (`council_review`), **Crawling review** stale-gate detection (`crawling_review`), automated **Gate ratchet check** promotion workflows, and human escalation flows.
3. Hardened ML / RL Policy Tuning: collect verified trajectory records (`emit_telemetry`) in `shadow_eval` mode, train offline contextual bandits (`contextual_bandit_router`) and stage/skill priority weights strictly inside locked deterministic safety bounds.
4. Enterprise Guardrails (Open-Source First): activate SSO/OIDC and RBAC/ABAC (`keycloak`), rotating secrets (`openbao`, `infisical`), ephemeral container sandboxes (`docker-sandbox`), PII filtering (`presidio`), Postgres/Redis checkpointing, distributed tracing (`opentelemetry`, `langfuse`, `arize-phoenix`), durable workflow queues (`temporal`), and supply-chain checks (`pip-audit`, `trivy`, SBOM, signed commits).
5. Product Separation: separate developer-focused **Dev harness** workflows from non-technical end-user **Prod harness** experiences with strict tenant isolation.
