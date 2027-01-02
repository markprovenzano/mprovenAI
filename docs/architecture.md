# mprovenAI Architecture

Authoritative architecture specification for mprovenAI. This document, `GLOSSARY.md`, `catalogs/`, and GitHub Issues serve as the enduring source of truth for human end users, contributors, and AI development harnesses alike.

## System Invariants

- Every layer (deterministic checks, models, and humans) is assumed fallible; the architecture actively surfaces disagreement for review.
- Full statelessness across invocations — each call driven solely from a minimal **Ledger** projection and relying exclusively on its projected slice — is the core execution target; the **Ledger** on disk (`ledger/current.json`, shaped by `catalogs/schemas/ledger.json`) is the sole durable state.
- One **Harness** invocation produces one primary output matching a validated schema; additional required actions route to distinct downstream harnesses.
- **Deterministic gates** execute ahead of any model call and ahead of any state commit.
- Language in prompts, skills, catalogs, and documentation uses positive framing; negative constraints live exclusively in **Deterministic gates**.
- The core system stays multi-user and model-agnostic: per-user preferences and credentials live in isolated **User configuration** and external secret stores, and model or router identifiers appear solely as selectable catalog entries.
- Selectable model entries in `catalogs/models/` (`catalogs/models.json`) validate strictly against `catalogs/schemas/models.json` across `"planned"`, `"active"`, and `"paused"` standby statuses, keeping model and router selection declarative in catalogs and user configuration.

## Repository & Layered Package Layout (`src/mprovenAI/`)

Core Python source lives in a standard, installable `src/` layout configured via `pyproject.toml`:

- `src/mprovenAI/projection/`: pure **Context projection** (`project.py`, pure-stdlib **AST repo map** builder `repo_map.py`, and **Symbol-scoped context slicing** reader `symbol_slicer.py`) accepting skill metadata, caller-supplied **Projection profile** configs from `catalogs/input_formats.json`, optional `repo_map` and `symbol_slices` payloads, bounded `retry_context`, and text `redactor` callables solely through explicit interfaces with zero imports from `mprovenAI.harness`, `adapters`, or I/O and network stdlib modules. Core bridge `src/mprovenAI/harness/ast_projection.py` exposes these pure AST helpers across the **Adapter boundary**.
- `src/mprovenAI/harness/`: **Harness** loop (`harness.py` and `loop/`, including **Bounded branching sub-loop** coordination in `loop/branching.py` / `loop/branch_merge.py` and **Bounded task-graph worktrees** planning in `loop/task_graph.py` / `loop/task_graph_exec.py`), runtime policy, approval, resilience, secret/PII redaction, and trajectory evaluation (`runtime_policy.py` and `policy/`), catalog routing and **Shadow evaluation** (`routing.py` and `routing_engine/`), **Deterministic gates** (`gates.py`, `gate_ratchet_canaries.py`, `code_checks.py`, `code_check_rules/`, `architecture_checks/`, `catalog_hygiene.py`, `catalog_hygiene_checks/`, `run_gates.py`, `gate_runners/`), strict JSON Schema validation (`validate.py`), inline skill resolution and **Check selection policy** (`skills.py` and `skill_engine/`), guided onboarding (`onboarding.py` and `onboarding_engine/`), **README reflection loop** (`reflect_readme.py`), and deterministic handlers (`handlers/init.py`).
- `catalogs/` & `catalogs/schemas/`: single source of truth for all active and `"planned"` capabilities — including **Core skills** (`catalogs/skills/01_core_skills.json`), scoped **Skills** (`catalogs/skills/02_scoped_skills.json`, `99_planned_candidates.json`), and the authoritative **Catalog registry** in `catalogs/meta.json` — paired with Draft 2020-12 schemas tagged with **Schema maturity** (`"stable"` or `"provisional"`).
- `adapters/`: isolated **Adapter boundary** outside `src/mprovenAI/` (enforced by **Module boundary check** and structured into layers `0..7` by **Adapter layer DAG gate**), exposing PEP 562 lazy re-exports in `adapters/__init__.py`. Covers contracts and edge-only `secret://` resolution, the **Generic transport adapter**, **Unified quota engine** and **Offline drain mode**, read-only model checks and **Audit verdict** validation, workspace-confined sandboxing and autonomous dogfood building, catalog ingestion and **Idea triage**, async eval sweeps and **Eval analytics warehouse** projection, **SYS-001 end-to-end pipeline**, **Unified CLI**, and offline `adapters/runtime_invariants/`. See `docs/adapters-reference.md` for the complete per-layer table.
- `docs/` & `tests/`: enduring architecture specification (`docs/architecture.md`), table-driven adapter reference (`docs/adapters-reference.md`), catalog ingestion guide (`docs/catalogs-and-ingestion.md`), and domain-organized `tests/test_*.py` suites using synthetic fixtures for algorithms and structural invariants for live catalogs.

## Dynamic Adaptive Harness Loop & RL Readiness

`src/mprovenAI/harness/harness.py` (with helpers in `loop/`) resolves the active profile from `catalogs/harnesses.json` and active loop definition from the **Loop topology catalog** (`catalogs/loop_topologies.json`), adapting execution stages and iteration bounds to the active goal. The classic 6-step loop (`deterministic_six_step`) sits alongside read-only, telemetry-instrumented, human-gated, adversarial, crawling-audit, and council topologies.

Optional `bounded_branching_policy` and `task_graph_policy` caps drive **Bounded branching sub-loop** execution (`run_bounded_branching_subloops`) and **Bounded task-graph worktrees** (`run_bounded_task_graph`, `run_task_graph_in_worktrees`) so parent/child slices and DAG waves stay inside catalog bounds, isolate edits in ephemeral worktrees, merge verified disjoint deltas fail-closed, and roll back cleanly on failure.

### Registered Execution Stages

Profiles compose ordered sequences from ten registered stages:

1. `load_state` (core): reconstruct active state solely from the local **Ledger** file.
2. `project_context` (core): resolve step **Skill** contracts from `catalogs/skills.json`, select a **Projection profile** from `catalogs/input_formats.json`, build a minimal slice via pure **Context projection**, and evaluate catalog routing plus optional **Shadow evaluation** against `catalogs/models.json`, `catalogs/routers.json`, **Goal context**, and **Usage snapshot**.
3. `pre_call_gates` (core): run locked zero-token **Deterministic gates** (including **Runtime secret redaction gate**) plus active `pre_call` rules from `catalogs/gates.json` and **Failure catalog** safeguards from `catalogs/failures.json`.
4. `invoke_handler` (core): pass only the projected slice (plus bounded retry context) to an injectable `StepHandler` callable composed at the edge from `adapters/contracts.py` or `adapters/onboarding.py`. Transport, offline, timeout, and quota faults classify cleanly against `catalogs/failures.json`, retry inside `catalogs/resilience.json` bounds, and surface plain-English `user_guidance` while preserving the disk **Ledger** intact.
5. `adversarial_review` (optional expansion): execute an adversarial challenge check ahead of final validation, recording a **Roadblock record** whenever disagreement surfaces.
6. `post_call_gates` (core): validate candidate deltas against `catalogs/schemas/step_decision.json`, enforce **Runtime secret redaction gate**, run active `post_call` gates, update `attempt_counts`, merge bounded roadblock summaries, and validate the resulting **Ledger** against `catalogs/schemas/ledger.json`.
7. `gate_ratchet_review` (optional expansion): evaluate a gap-crossing review record via `evaluate_gate_ratchet` ahead of promoting a model-resolved rule into a zero-token **Deterministic gate**.
8. `human_approval_gate` (optional expansion): invoke `approval_callback` whenever catalog **Approval policy** evaluation (`mode`, `trigger_conditions`, `complexity`, `require_human_approval`) requires confirmation ahead of committing.
9. `commit_state` (contractible): persist the updated **Ledger** atomically via temporary file replacement so interruptions preserve replay safety.
10. `emit_telemetry` (optional expansion): emit a redacted, schema-valid **RL trajectory record** (`catalogs/schemas/rl_trajectory_record.json`) across passing and blocked outcomes using catalog penalty weights.

### Goal-Driven Expansion, Contraction, Resilience & Roadblock Loop

Each harness profile declares an **Adaptive loop policy**, catalog-driven **Approval policy** (`none`, `on_mutation`, `on_high_stakes`, or `always` with zero hardcoded harness-name branches), resilience policy (`catalogs/resilience.json`), and **RL tuning policy**:

- Fail-closed bounds: omitting `adaptive_loop_policy` disables stage expansion, contraction, and iteration scaling by default; `resolve_effective_max_iterations` scales strictly within `[min_iterations, max_iterations_cap]`.
- Adaptive stages: complex or `high_stakes` goals insert permitted optional stages in canonical invariant-preserving order; `minimal` or `read_only` goals drop permitted contractible stages while keeping locked core stages (`load_state -> project_context -> pre_call_gates -> invoke_handler -> post_call_gates`) ordered ahead of any commit.
- Bounded resilience & roadblocks: `run_loop` honors `catalogs/resilience.json` (`max_retries`, `backoff_strategy`, **Retry pacing mode** `schedule_only` or `sleep_enabled`, **Usage update policy** `none` / `in_memory_retry` / `propagate_to_caller`, `circuit_breaker_threshold`), emitting redacted **Roadblock record** payloads persisted via the active **Roadblock persistence policy** (`ledger_embedded`, `companion_jsonl`, `dual_ledger_and_jsonl`, `callback_only`).
- Catalog routing & **Multi-tier delegation**: `src/mprovenAI/harness/routing.py` scores candidate slots from `catalogs/models.json` and `catalogs/routers.json` over capabilities, `context_tier`, `privacy_tier`, delegation rules, usage health/cooldowns, and acyclic `fallback_chain` graphs, emitting counterfactual **Shadow evaluation** propensities inside `rl_trajectory_record`.

### Harness Profiles

- **Dev harness** (`dev`, active default): adaptive local workspace loop for developing schemas, gates, skills, and source code.
- **Prod harness** (`prod`, planned): isolated compute loop for non-technical end users with mandatory `human_approval_gate` and zero safety-stage contraction.
- Review, crawling, and council profiles (`ci_review`, `crawling_review`, `council_review`, planned): read-only PR review, **Crawling review** drift detection, and high-stakes **Council** arbitration topologies.

## Stateless Agents, Core Skills & Disk Ledger

- `catalogs/skills/` (`catalogs/skills.json`) is the sole single source of truth for **Skills** (the legacy `skills/` directory is retired). Four universal **Core skills** (`compact-handoff`, `one-primary-output`, `positive-framing`, `scope-to-projected-slice`) apply to every microstep, while step, governance, onboarding, verification (including **Check selection policy**), and review skills activate selectively by `steps` and `applies_to_harnesses`.
- The **Ledger** on disk (`ledger/current.json`, gitignored) stores `phase`, `open_questions`, `artifacts`, `attempt_counts`, and `audit_log` conforming to `catalogs/schemas/ledger.json`, while companion JSONL queues (`ledger/*.jsonl`) capture detailed redacted roadblocks when configured.
- The **README reflection loop** (`src/mprovenAI/harness/reflect_readme.py`) runs outside the main loop, reading `catalogs/file_relationships.json`, `catalogs/gates.json`, and `docs/public_snapshot.json` to refresh the marker-delimited status block and verified coverage badge in `README.md`.

## Deterministic Gates, Enterprise Code Quality & CI

Zero-token deterministic gates run ahead of every commit and merge via `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, supporting `--changed-files`, `--harness`, `--profile`, `--force-full`, and `--plan-only` through the **Check selection policy** while defaulting to the full active gate suite.

### Enterprise Code-Quality Philosophy

mprovenAI enforces structural code quality using industry-standard complexity, boundary, and behavioral metrics rather than artificial file-squeezing:

- Function complexity & length discipline: `complexity_cap` enforces McCabe cyclomatic complexity `<= 10`, while **Function length ratchet gate** (`function_length_ratchet_gate` in `catalogs/gates/05_architecture_ratchets.json`) caps all newly added functions at `<= 60` lines and locks legacy oversized functions under a strictly non-increasing per-function ratchet.
- One-way layer DAG, cycle cap & lazy-import ratchet: **Adapter layer DAG gate** (`adapter_layer_dag_gate` in `catalogs/gates/05_architecture_ratchets.json`) enforces one-way `adapters/` layers (`0..7`) across both absolute and resolved relative imports, bounds inter-package cycles via Tarjan SCC, and ratchets `# noqa: PLC0415` function-level lazy imports strictly downward.
- Offline behavioral invariants: **Adapter runtime invariants gate** (`adapter_runtime_invariants_gate` in `catalogs/gates/04_ci_and_deployment_gates.json`) runs five offline, edge-mocked, `:memory:` SQLite contracts in `adapters/runtime_invariants/` via isolated subprocess execution (`gate_runners/runtime_invariants.py`, preserving zero `adapters/` imports in `src/mprovenAI/`) in under two seconds.
- 1,000-line God-file backstop & pure AST slicing: `complexity_cap` enforces an unconditional `1,000`-line Python module ceiling (`max_file_lines = 1000`, aligned with pylint C0302 and SonarQube standards and locked by **Curation cap-ratchet gate** while keeping operational JSON catalog shards `<= 500` lines). Small local models navigate modules cleanly via pure-stdlib **AST repo map** and **Symbol-scoped context slicing** (`src/mprovenAI/projection/repo_map.py`, `symbol_slicer.py`) instead of fragmenting cohesive logic into tiny files.

### Active Gate Inventory by Domain

- Framing, contracts & review (`01_core_framing_and_contracts.json`): `negative_framing_detector`, `stateful_drift_detector`, `structural_validator`, `handoff_presence_gate`, `conversation_history_check`, `projected_prompt_history_check`, `handoff_check`, `skill_contracts_check`, `failure_mode_safeguard_check`, `output_format_selection_check`, `multi_user_agnostic_check`, `agnostic_tooling_check`, `disagreeable_harness_check`, `disagreeable_crawl_check`, `multi_source_pipeline_check`, `gate_ratchet_check` (with **Gate-ratchet canary** shadow verification), and **Distinct model-family gate** (`distinct_model_family_gate`).
- Security, boundaries & anti-hardcoding (`02_security_and_boundaries.json`): `anti_hardcoding_gate`, **Uncataloged policy cap gate** (`uncataloged_policy_cap_gate` and **Static-knob ratchet**), `secret_scan`, **Runtime secret redaction gate**, `lockfile_check`, `complexity_cap` (McCabe `<= 10`, unconditional `max_file_lines = 1000`), **Module boundary check**, `static_security_scan`, `sandbox_boundary_check`, **Claim verification** (`claim_vs_execution_verification`), `build_and_artifact_verification`, and **Dev preflight check**.
- Catalog hygiene & live wiring (`03_catalog_and_roadmap_hygiene.json`): `domain_term_check`, `source_of_truth_drift_check`, `same_commit_source_of_truth_check`, `catalog_integrity_check`, **Model activation gate**, **Harness topology parity check**, **Provider quota control-plane gate**, **Canonical model slot naming gate**, **Live wiring contract gate** (AST verification of Single Quota Authority, outbound token clamping, drain expiry refresh and `KeyboardInterrupt` preservation, legacy alias resolution, and watchlist secret-override handoff), `catalog_onboarding_and_retention_gate`, **Curation cap-ratchet gate**, **Package-sprawl and doc-budget gate** (`<= 25` modules per package junk-drawer backstop and `<= 1800`-char paragraphs across `docs/architecture.md` and `HANDOFF.md`), `roadmap_archiving_gate`, **Catalog normalization gate**, and `public_snapshot_schema_check`.
- CI, behavioral invariants & architecture ratchets (`04_ci_and_deployment_gates.json`, `05_architecture_ratchets.json`): `pr_metadata_check`, `ci_workflow_guardrail_check`, `unit_and_integration_test_suite`, `test_coverage_threshold` (`>= 80%`), `codecov_coverage_upload`, **Adapter runtime invariants gate**, **Function length ratchet gate**, and **Adapter layer DAG gate**.

### Local Hooks, Quiet Checks & Thin CI

- Local hooks (`.pre-commit-config.yaml`) run `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, and the `pre-push` `block-direct-main-push` guard (`scripts/block_direct_main_push.py`).
- Local verification defaults to `scripts/run_quiet_checks.ps1` (`-Fast`, `-Serial`, `-Workers`, `-ShardTimeout`, wrapping `scripts/quiet_checks.py` and `quiet_checks_parallel.py`), using LPT timing bin-packing (`ledger/test_timings.json`), `stdin=subprocess.DEVNULL` isolation, `--core=sysmon` auto-detection, live `[shard i/n]` progress streaming, and scrubbed `MPROVENAI_*` / `BW_SESSION` subprocess environments.
- GitHub Actions (`.github/workflows/gates.yml`) stays a thin runner executing Gitleaks, `run_gates`, `coverage` (`--fail-under=80`), and OIDC Codecov upload with canary overrides (`MPROVENAI_LOCAL_MODEL=canary-local-model`, `MPROVENAI_LOCAL_ENDPOINT=http://localhost:9999/v1`). `.github/workflows/sync-public-snapshot.yml` refreshes `docs/public_snapshot.json` and runs `reflect_readme`, and `.github/workflows/sync-ingestion-contract.yml` syncs `docs/INGESTION_CONTRACT.md` to Google Docs.
- Gate rollout rule: every new gate starts scoped to verified targets, existing source-of-truth files pass ahead of CI enforcement, and any exception records an exact target identifier and rationale in the same change.

## Catalogs as Data

Every selectable capability lives as strict Draft 2020-12 JSON under `catalogs/` (paired with `catalogs/schemas/`). Core readers load single files or lexicographically ordered `catalogs/<name>/*.json` domain shards transparently via `load_catalog_payload` and `iter_catalog_source_files` (`shard_loader.py`), rejecting duplicate IDs and checking per-shard line caps (`line_ratchet.py`, operational shards `<= 500` lines, `split_candidates=[]`).

| Catalog | Canonical Key & Shards | Ownership |
| :--- | :--- | :--- |
| **Gates catalog** | `catalogs/gates/` (5 shards, `gates.json`) | Active and planned **Deterministic gates**, execution phases, RL penalties, workflow markers, and ratchet baselines. |
| **Models catalog** & companions | `catalogs/models/` (7 shards), `model_capabilities/` (2 shards), `onboarding_profiles/` (4 shards), `models_retired.json` | 3NF provider-agnostic local/cloud model slots, normalized **Capability labels**, centralized onboarding and modality patterns, and permanent **Retired models catalog** tombstones. |
| **Provider quotas catalog** & **Resilience catalog** | `catalogs/provider_quotas.json`, `catalogs/resilience.json`, `catalogs/failures.json` | Declarative quota scopes, DST resets, scarcity/drain policies, AIMD pacing, per-cycle budgets, retry/backoff policies, and **Failure catalog** safeguards. |
| **Harnesses catalog** & **Loop topology catalog** | `catalogs/harnesses.json`, `catalogs/loop_topologies.json`, `catalogs/routers.json` | Harness profiles bound via `default_loop_topology_id`, **Adaptive loop policy**, **Approval policy**, `bounded_branching_policy`, `task_graph_policy`, and attribute-driven **Routers catalog**. |
| **Skills catalog**, **Tools catalog** & contracts | `catalogs/skills/` (3 shards), `catalogs/tools/` (5 shards), `roles.json`, `input_formats.json`, `output_formats.json`, `templates.json` | Inline **Core skills** and scoped **Skills**, deterministic and sandboxed tools, roles, **Projection profile** configs, recipient-bound output schemas (`audit_verdict`, `execution_plan`, `session_kickoff_card`), and prompt blocks. |
| **Golden eval benchmark** & **Golden trajectory** | `catalogs/eval_benchmarks/` (3 shards), `catalogs/golden_trajectories.json` | Core and Layer 2 executable real-work suites, **Gate-ratchet canary** contracts, `model_lineage_policy`, `local_roster_hygiene_policy`, and full-run trajectory assertions. |
| **Secrets catalog** & onboarding | `catalogs/secrets.json`, `catalogs/onboarding_presets.json` | Ranked external secret-store adapters (`bitwarden`, `os_keyring`, `local_env`, planned `openbao` / `infisical`) and plain-English preset templates keeping raw credentials outside Git. |
| **Memory catalog**, **Telemetry catalog** & governance | `memory.json`, `telemetry.json`, `principles.json`, `file_relationships.json`, `meta.json` | Disk **Ledger** and JSONL roadblock queues, RL trajectory exporters and **Outcome profile** weights, twelve enduring principles, reflection links, and **Catalog registry** with **Catalog retention class** tiers. |
| **Roadmap catalog** & **Completed roadmap catalog** | `catalogs/roadmap.json`, `catalogs/roadmap_completed/` (6 shards) | Forward-looking slug-keyed DAG ranked by **Roadmap prioritization policy** plus archived completed slices with PR and commit provenance. |

See `docs/catalogs-and-ingestion.md` for the full catalog guide and `"planned"`-first ingestion procedure.

## Owning Catalog Decisions

Permanent architectural decisions live in the domain catalog that owns each invariant. The deterministic 6-step harness and atomic disk **Ledger** live in `catalogs/loop_topologies.json` (`deterministic_six_step`) and `catalogs/memory.json` (`disk_ledger_default`), selected through `catalogs/harnesses.json`. The `src/mprovenAI/` layout and pure `projection/` boundary live in `module_boundary_check` inside `catalogs/gates/`. External `adapters/` isolation and edge-only `secret://` resolution live in `catalogs/secrets.json` and that same boundary gate.

## End-User Setup Walkthrough (Point A to Point B)

This plain-English walkthrough guides new and non-technical users from a fresh repository copy to a verified first microstep without assuming Ollama is installed and while keeping every credential outside Git, catalogs, logs, and telemetry.

### Step 1: Prepare Your Local Python Environment

1. Create and populate the project-local `.venv`:
   - Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
   - macOS / Linux: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then export `PYTHONUTF8=1` and `PYTHONPATH=src`.
2. Confirm baseline workspace health with deterministic zero-token checks: `python -m mprovenAI.harness.run_gates`.

### Step 2: Check Local Runtime Availability and Choose Local vs. Cloud Path

Run `python -m adapters.cli doctor` (or `python -m adapters.model_check --setup [--secret-backend <adapter_id>]`) to probe cataloged local loopback `probe_endpoints` (honoring `OLLAMA_HOST` and IPv4 `127.0.0.1`), inspect installed `/v1/models` tags, rank secret backends strictly by `catalogs/secrets.json` `preference_rank`, and generate a schema-valid **Usage snapshot** for automatic cloud failover when local runtimes are offline:

- **Path A — Local Ollama (Private, Zero API Keys)**: start `ollama serve` (`http://localhost:11434`), pull a local tag (for example `qwen3:8b`, `qwen3.8:27b`, or `qwen3:32b`), and select cataloged slots (`local_ollama_qwen3_8b`, `local_ollama_qwen3_8_27b`, `local_ollama_qwen3_32b`) or supply `upstream_model_overrides`. Skip Step 3 when running strictly locally.
- **Path B — Alternate Local OpenAI-Compatible Server (Zero API Keys)**: point LM Studio, vLLM, or llama.cpp through `local_openai_compatible_workstation` (`http://localhost:1234/v1`) or `local_vllm_high_throughput` (`http://localhost:8000/v1`).
- **Path C — Cloud or Routed Fallback Path (External Secret Store Only)**: pair local slots with canonical cloud slots across NVIDIA NIM, Groq, Google Gemini, OpenRouter, Mistral, SambaNova, Cohere, Z.ai GLM, or Cloudflare Workers AI via **Multi-tier delegation**, customize overrides in isolated **User configuration**, and complete Step 3.

### Step 3: Set Up an External Secret Store (`catalogs/secrets.json`)

Core Python code passes only opaque `secret://<adapter_id>/<scope>/<key_name>` **Secret reference** URIs while `adapters/secrets.py` resolves raw credentials strictly at the outbound transport edge behind `SecretValue`:

1. Bitwarden (`bitwarden`, preferred rank 1): install `bw`, run `bw login` and `bw unlock` (export `BW_SESSION`), store item `mprovenAI/<scope>/<key_name>`, and reference `secret://bitwarden/<scope>/<key_name>`.
2. OS Keyring (`os_keyring`, desktop fast path rank 2): `pip install keyring`, store via `python -m keyring set mprovenAI:<scope> <key_name>`, and reference `secret://os_keyring/<scope>/<key_name>`.
3. Ephemeral Shell Environment (`local_env`, zero-install fast path rank 3): export `MPROVENAI_SECRET_<SCOPE>_<KEY_NAME>` in your active shell and reference `secret://local_env/<scope>/<key_name>`.
4. Enterprise Vaults (`openbao`, `infisical`, planned ranks 4–5): cataloged for organization-scale leased credentials and rotation.

### Step 4: Verify with Redacted Probes and Run a First Microstep

1. Run redacted secret and slot readiness probes via `adapters.verify_guided_secret_onboarding(..., probe_resolve=True)` and `adapters.verify_guided_model_onboarding(..., probe_secret=True, probe_endpoint=True)`.
2. Compose `adapters.build_live_execution_handler(...)` and invoke `mprovenAI.harness.harness.run_step(...)` to verify deterministic pre/post-call gates, secret redaction, and atomic **Ledger** commits.
3. Run operator workflows through the **Unified CLI** (`python -m adapters.cli doctor --compute-cloud --quota`, `check "<prompt>"`, `drain --for 4h --dry-run`, `build "<task>" --dry-run`, `maintain`, `onboard-model --from-warehouse`, `discover-trending`, `scout-oss`, or `triage [--from-gdoc] [--publish]`).

## Headroom-Aware Routing & Cross-Family Verification

**Headroom-aware routing** (`adapters/quota_parts/compute_cloud.py`, governed by `compute_cloud_routing_policy` in `catalogs/resilience.json`) closes the empirical routing loop across `select_slots_with_feedback`, `rank_candidates_with_feedback`, and `select_pipeline_route`. It merges `eval_warehouse.sqlite` signals, `ledger/analytics/reward_calibration.json`, and `ledger/routing_feedback.json` read-only into a Beta-Binomial UCB/posterior utility weighted by live pool headroom, token efficiency, and VRAM-aware latency fit while preserving `catalogs_mutated: False`.

To enforce independent cross-checking on every job, the blocking **Distinct model-family gate** (`distinct_model_family_gate`) normalizes upstream model IDs into **Canonical model family** stems via `model_lineage_policy` in `catalogs/eval_benchmarks/01_core_benchmarks.json` while keeping **Canonical model lineage** exact for cross-host failover. Runtime execution fails closed when Drafter and Checker share a canonical provider or family unless `--allow-same-family` is explicitly supplied, while **Warehouse model self-graduation** remains free to onboard multiple verified models per provider or family.

To keep routing derived from live telemetry, **Uncataloged policy cap gate** and the **Static-knob ratchet** scan `adapters/**/*.py` and policy JSON catalogs so numeric caps stay declared in catalogs or explicit safety invariants rather than accumulating inline literals.

## Plain-English Operator Surface

Non-technical sessions start at the **Unified CLI** (`python -m adapters.cli`), while `adapters.model_check`, `adapters.ingest`, and `adapters.dogfood` remain directly invocable. All commands default to read-only or dry-run (`catalogs_mutated: False`) until `--apply` or `--publish` is supplied:

- `doctor [--show-paused] [--show-discovered] [--compute-cloud] [--quota] [--show-billing-gated] [--unlock-billing-provider PROVIDER]`: runtime health check, 24h mutually exclusive cloud `/models` discovery summary, **Compute cloud bench**, and **Unified quota engine** window table collapsing `tier_unavailable` rows by default.
- `drain [--for DURATION | --until HH:MM | --until-reset] [--mode calibrate|work|mixed] [--use-post-reset-budget] [--max-cost-usd USD] [--dry-run]`: **Offline drain mode** scheduling expiring-quota-first cloud waves and warm-block local GPU lanes with Layer 1 activation bootstrap, Layer 2 reset-proportional pacing, cooperative cutoffs, and redacted Morning Brief reports under `ledger/drain_reports/`.
- `check "<prompt>" [--allow-same-family] [--verbose]`: one unpinned Drafter-Checker-Gate pass with fail-closed **Audit verdict** enforcement, **Distinct model-family gate**, and collapsed one-line **Quota governor** output when pools are clear.
- `build "<task>" [--workspace PATH] [--dry-run]`: autonomous dogfood builder loop attaching existing workspace files named in `--task`, applying whole-line surgical `replace` patches, running zero-token **Claim verification**, and supporting external workspaces outside the repository root.
- `ingest <batch.json> [--apply]` & `triage [--from-path PATH] [--from-gdoc] [--publish] [--keep-hopper-cards] [--reprocess-staged]`: source-agnostic `"planned"` candidate staging, **Ingestion contract** export (`docs/INGESTION_CONTRACT.md`), and **Idea triage** tracked in the **Triage ledger** (`ledger/triage_ledger.json`, launched on Windows via `scripts/run_hopper.cmd`).
- `maintain [--apply] [--eval-traces PATH]` & `onboard-model [--from-warehouse] [--apply] [--open-pr]`: recency-scoped **Model-health maintenance** plus read-only **Local roster hygiene**, and **Warehouse model self-graduation** with 3NF overflow sharding, gate rollback, and PR handoff.
- `discover-trending [--known-fit-only]` & `scout-oss [--repo OWNER/REPO]`: strictly read-only **Trending model scout** and **OSS pattern scout** workflows preserving `catalogs_mutated: False`.

## Notebook-to-Catalog Candidate Staging Plan

Contributors organizing `"planned"` skills, tools, or model slots outside the coding harness can stage compact JSON candidate batches matching `preset_id` values in `catalogs/onboarding_presets.json` (`local_ollama_model`, `local_openai_compatible_model`, `cloud_routed_model`, `scoped_inline_skill`, `reusable_cli_or_mcp_tool`, `guided_secret_reference`) while keeping raw secrets strictly outside notebooks and phrasing all fields affirmatively. Validate staged batches non-destructively via `draft_planned_candidate_batch` or `python -m adapters.ingest --input <batch.json>` ahead of `--apply` and PR review.

## Future Roadmap & Enterprise Guardrails Governance

Future work is ranked dynamically by compounding value via the **Roadmap prioritization policy** in `catalogs/roadmap.json`, with merged milestone provenance archived in `catalogs/roadmap_completed/`. Open forward work spans five tracks:

1. Clean-State Modularity & Catalog Scale: build on Layer 6 `adapters/drain/`, consolidated `adapters/model_check_parts/` (19 modules), and nested `adapters/eval_parts/` bounded subpackages (`benchmarks/`, `canaries/`, `scheduling/`, `execution/`, `faults/`, `scoring/`, each `<= 10` modules under the `25`-module junk-drawer backstop), preserve normalized companion catalogs and canonical slot naming, shrink the remaining Layer 3–5 cycle downward, and evaluate deferred SQLite/PostgreSQL/DuckDB storage graduation once scale triggers fire.
2. Multi-Agent Review, Claim Verification & Ratchet Automation: build on archived **Claim verification**, **Quota governor**, **Golden eval benchmark**, **Golden trajectory**, **Unified CLI**, and **Bounded task-graph worktrees** foundations toward **Council** arbitration, **Crawling review** stale-gate detection, and automated **Gate ratchet check** promotion workflows.
3. Hardened ML / RL Policy Tuning: collect redacted trajectories in `shadow_eval` mode and calibrate offline contextual bandits (`contextual_bandit_router`) strictly inside locked deterministic safety bounds.
4. Open-Source Enterprise Guardrails: activate planned SSO/OIDC (`keycloak`), rotating vaults (`openbao`, `infisical`), container sandboxes (`docker-sandbox`), PII filters (`presidio`), Postgres/Redis checkpointing, distributed tracing (`opentelemetry`, `langfuse`, `arize-phoenix`), durable queues (`temporal`), and supply-chain checks (`pip-audit`, `trivy`, SBOM).
5. Product Separation: deliver `thin-local-ui-and-edge-bridge` once human sign-off activates its triggers, cleanly separating developer **Dev harness** operations from non-technical **Prod harness** sessions with strict tenant isolation.
