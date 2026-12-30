# mprovenAI

> 🎧 **Prefer to listen?** Hear the 5-minute architecture overview on the [mprovenAI Listening Room](https://markprovenzano.github.io/markprovenzano/#audio-overview).

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![CI: gates-and-tests](https://github.com/markprovenzano/mprovenAI/actions/workflows/gates.yml/badge.svg?branch=main)](https://github.com/markprovenzano/mprovenAI/actions/workflows/gates.yml)
[![Coverage](https://img.shields.io/badge/Coverage-88.0%25-2ea44f.svg)](https://codecov.io/gh/markprovenzano/mprovenAI)
[![Release v0.1.0](https://img.shields.io/badge/Release-v0.1.0-2ea44f.svg)](https://github.com/markprovenzano/mprovenAI/releases/tag/v0.1.0)

**On this page:** [Current Status](#current-status) · [Unified CLI Quick Reference](#unified-cli-quick-reference) · [Architectural Direction](#architectural-direction) · [Local Development Workflow](#local-development-workflow-venv) · [Repository Map](#repository-map--authoritative-sources) · [Known Issues](#known-issues) · [License](#license)

Companion public repos: [markprovenzano/zero-token-gates](https://github.com/markprovenzano/zero-token-gates) · [markprovenzano/paired-canary-bench](https://github.com/markprovenzano/paired-canary-bench)

mprovenAI is a catalog-driven, RL-capable, stateless-leaning dynamic multi-model compute cloud spanning local GPU and cloud pools. For each small slice of work, empirical warehouse telemetry, live quota headroom, and RL/ML reward calibration select the best available models, roles, skills, and tools while deterministic zero-token checks gate every transition. Non-technical users run through the Prod harness, and the Dev harness applies those same checks to system changes.

Every layer — deterministic checks, models, and humans — is treated as fallible. Selectable capabilities live in strict Draft 2020-12 JSON catalogs, pure context projection reads from an atomic disk Ledger, external transports and secret stores stay isolated under `adapters/`, and every run captures redacted, schema-validated RL trajectories for continuous calibration.

```mermaid
flowchart LR
    Pools["Local GPU + Cloud Pools"]
    Router["Empirical Telemetry & eval_warehouse.sqlite Beta-Binomial Routing"]
    Pair["Cross-Host / Cross-Lineage Drafter + Checker"]
    Gates["Deterministic Zero-Token Gates"]
    PR["Human-Approved PR"]

    Pools --> Router --> Pair --> Gates --> PR
    PR -. "Redacted RL Traces" .-> Router
```

## Current Status

<!-- BEGIN_REFLECT_STATUS -->
Derived from `catalogs/gates.json`: catalogs/gates.json (gates): 47 active, 11 planned (58 total).
Derived from `docs/public_snapshot.json` (`v0.1.0`, commit `40e3c31`): 47/58 active gates, 730 unit tests, 88.0% coverage, 11/11 golden trajectories, 2/2 gate-ratchet canaries promotable, 1,366 verified eval runs.
<!-- END_REFLECT_STATUS -->

Refresh this derived status block anytime via `PYTHONPATH=src PYTHONUTF8=1 .venv/Scripts/python.exe -m mprovenAI.harness.reflect_readme` (reading `catalogs/gates.json` and `docs/public_snapshot.json` via `catalogs/file_relationships.json`).

## Unified CLI Quick Reference

All operational workflows run through `python -m adapters.cli` (defaulting to read-only or dry-run until `--apply` or `--publish` is passed):

| Command | Purpose |
| :--- | :--- |
| `python -m adapters.cli doctor [--compute-cloud]` | Probe local Ollama/workstation runtimes, secret backends, cloud `/models` caches, outage watchlist, and live compute-cloud headroom. |
| `python -m adapters.cli check "<prompt>"` | Run one unpinned cross-provider drafter and `AuditVerdict` checker pass through deterministic gates. |
| `python -m adapters.cli discover-trending [--known-fit-only]` | Scout trending open-weight models across Hugging Face, Ollama, and OpenRouter ranked by confirmed local VRAM fit (read-only). |
| `python -m adapters.cli scout-oss --repo <owner/repo>` | Assess open-source repositories and manifests for SPDX license fit, untrusted prompt-injection/secret safety, and dry-run tool previews. |
| `python -m adapters.cli onboard-model --from-warehouse [--apply --open-pr]` | Preview or self-graduate verified, live-available warehouse chat models with 3NF companions, gate rollback, and human-reviewed PR handoff. |
| `python -m adapters.cli build "<task>" [--dry-run]` | Run the sandboxed dogfood builder loop with whole-line surgical patches, claim verification, and cross-model diff review. |
| `python -m adapters.cli maintain [--apply]` | Propose recency-scoped model-health pause updates and surface read-only local Ollama roster hygiene advisories. |
| `python -m adapters.cli triage [--from-gdoc] [--publish]` | Classify raw intake notes, stage checker-approved planned catalog batches, and optionally publish a PR. |

## Architectural Direction

### 1. Stateless-Leaning Execution & Disk Ledger

- **Stateless Agents:** Each model or handler invocation receives only a fresh, minimal projected context slice for the current microstep with zero conversation history or hidden in-agent memory.
- **Disk Ledger (`ledger/current.json`):** The sole durable state on disk, shaped strictly by `catalogs/schemas/ledger.json` (`phase`, `open_questions`, `artifacts`, `attempt_counts`, `audit_log`, and optional bounded roadblocks). The Harness commits state atomically via temporary file replacement only after post-call deterministic gates and any required human approval pass.

### 2. Schema-Validated Catalogs as Single Source of Truth (`catalogs/` & `catalogs/schemas/`)

All runtime choices, guardrails, skills, models, routers, and roadmap slices live as declarative Draft 2020-12 JSON data validated on every commit by `catalog_integrity_check`:

- `catalogs/skills.json` — sole single source of truth for narrow universal Core skills (`compact-handoff`, `one-primary-output`, `positive-framing`, `scope-to-projected-slice`) and selectively scoped step, governance, and review skills (the legacy `skills/` directory is retired).
- `catalogs/models.json` & `catalogs/routers.json` — selectable provider-agnostic model capability profiles (local `ollama`, `vllm`, routed `litellm`, `openai_compatible`), transport and reachability parameters (`endpoint_url`, `upstream_model`, `api_path`, `health_paths`, `auth_header`, `auth_scheme`), quota policies, eval priors, deterministic rules, and counterfactual shadow-evaluation routers.
- `catalogs/harnesses.json`, `catalogs/input_formats.json`, `catalogs/output_formats.json`, `catalogs/resilience.json`, `catalogs/memory.json`, `catalogs/telemetry.json` — adaptive stage expansion/contraction policies, declarative `approval_policy`, pure projection profiles, bounded retry/circuit-breaker rules, selectable roadblock persistence modes, and RL trajectory export pipelines.
- `catalogs/gates.json`, `catalogs/failures.json`, `catalogs/tools.json`, `catalogs/secrets.json`, `catalogs/principles.json`, `catalogs/roles.json`, `catalogs/templates.json` — active and planned zero-token deterministic gates, failure safeguards, open-source tooling contracts, and abstract secret-store references.
- `catalogs/roadmap.json` & `catalogs/roadmap_completed.json` — lean forward-looking milestone roadmap and archived completed slice history.

### 3. Adaptive Harness Loop & RL Readiness (`src/mprovenAI/`)

- **Pure Context Projection (`src/mprovenAI/projection/`):** Accepts Ledger state, skill summaries, caller-supplied `catalogs/input_formats.json` profiles, bounded retry diagnostics, and text redactors solely through explicit interfaces with zero imports from `mprovenAI.harness`, `adapters`, or I/O and network stdlib modules (enforced by `module_boundary_check`).
- **Dynamic Harness (`src/mprovenAI/harness/`):** Resolves active profiles from `catalogs/harnesses.json`, expands or contracts optional stages (`adversarial_review`, `gate_ratchet_review`, `human_approval_gate`, `emit_telemetry`) per goal complexity while locking core deterministic pre-call and post-call gates, and keeps each concern in a thin facade plus a focused subpackage: `loop/`, `policy/` (`runtime_policy.py`), `routing_engine/` (`routing.py`), `gate_runners/` (`run_gates.py`), `catalog_hygiene_checks/`, `code_check_rules/`, `skill_engine/` (`skills.py`), and `onboarding_engine/` (`onboarding.py`). Routing logs shadow-evaluation propensity, roadblock capture persists redacted `roadblock_record` events, and the loop emits schema-valid `rl_trajectory_record` tuples (`catalogs/schemas/rl_trajectory_record.json`) for future offline bandits and constrained RL loops. Python modules stay at or under the `complexity_cap` 400-line ratchet, and JSON catalogs stay within `max_recommended_lines`.

### 4. Isolated `adapters/` Boundary & `secret://` Resolution

- External model transports, multi-backend secret resolvers, guided walkthrough helpers, runtime diagnostics, and telemetry exporters live strictly under `adapters/` outside `src/mprovenAI/`:
  - `adapters/contracts.py` defines pure-stdlib protocols (`ModelAdapter`, `SecretResolver`, `EnvSecretResolver`, `SecretResolverRegistry`, `TelemetryExporter`), redacting `SecretValue` wrappers, opaque `secret://<adapter_id>/<scope>/<key_name>` URI validation, and edge composition builders (`build_step_handler_from_adapter`, `build_fallback_step_handler`, `build_routed_step_handler`, `build_telemetry_callback`, `build_roadblock_callback`).
  - `adapters/secrets.py` provides `BitwardenSecretResolver` (preferred vault), `OsKeyringSecretResolver` (desktop fast path), `list_secret_backend_options`, and `build_default_secret_resolver_registry` governed declaratively by `catalogs/secrets.json`.
  - `adapters/onboarding.py` provides explicit Ollama readiness prompting (`assess_ollama_readiness`), non-technical walkthrough composition (`build_end_user_setup_walkthrough`), redacted secret/model readiness checks, and `build_live_execution_handler` (see the full Point A to Point B End-User Setup Walkthrough in `docs/architecture.md`).
  - `adapters/transport.py` provides `GenericCatalogModelAdapter`, a stdlib-only HTTP transport implementing `ModelAdapter` driven strictly by `catalogs/models.json` request metadata with zero hardcoded model names or routing choices.
  - `adapters.model_check --doctor` & `adapters.eval_sweep` — runtime diagnostics checking local/cloud slot readiness and multi-slot evaluation sweeps across configured models.
- Core modules under `src/mprovenAI/` maintain zero imports from `adapters/` (verified by `module_boundary_check`) and enforce sandboxed command execution boundaries, while `runtime_secret_redaction_gate` and `model_activation_gate` guard prompts, deltas, roadblocks, and telemetry against unredacted secrets and PII.

## Local Development Workflow (`.venv`)

Create and activate a project-local virtual environment with editable install and dev dependencies:

### Windows PowerShell

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e . --group dev
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = "src"

.venv\Scripts\pre-commit.exe run --all-files
.venv\Scripts\python.exe -m mprovenAI.harness.run_gates
.venv\Scripts\coverage.exe run -m unittest discover -s tests -v
.venv\Scripts\coverage.exe report -m --fail-under=80
```

### POSIX Shells (Linux / macOS)

```bash
python3 -m venv .venv
.venv/bin/pip install -e . --group dev
export PYTHONUTF8=1
export PYTHONPATH=src

.venv/bin/pre-commit run --all-files
.venv/bin/python -m mprovenAI.harness.run_gates
.venv/bin/coverage run -m unittest discover -s tests -v
.venv/bin/coverage report -m --fail-under=80
```

`pre-commit` runs `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, and the full catalog-driven deterministic-gates suite locally ahead of commit. GitHub Actions (`.github/workflows/gates.yml`) stays a thin runner executing Gitleaks, `mprovenAI.harness.run_gates`, coverage (`--fail-under=80`), and Codecov upload.

## Repository Map & Authoritative Sources

| Path | Role |
| :--- | :--- |
| `src/mprovenAI/` | Installable core Python package (`harness/` facades plus `loop/`, `policy/`, `routing_engine/`, `gate_runners/`, `catalog_hygiene_checks/`, `code_check_rules/`, `skill_engine/`, and `onboarding_engine/`; pure `projection/`). |
| `adapters/` | Isolated transport, credential-store, diagnostics and evaluation (`model_check`, `eval_sweep`), and telemetry adapter boundary outside `src/mprovenAI/`. |
| `catalogs/` & `catalogs/schemas/` | Strict Draft 2020-12 JSON catalogs and centralized schemas (including `catalogs/roadmap.json`, `catalogs/skills.json`, `catalogs/models.json`, and `catalogs/routers.json`). |
| `docs/architecture.md` | Enduring architecture specification. |
| `docs/catalogs-and-ingestion.md` | Catalog map and entry ingestion guide. |
| `docs/INGESTION_CONTRACT.md` | Ingestion contract synced via GitHub Actions to external intake docs. |
| `GLOSSARY.md` | Authoritative repository domain language enforced by `domain_term_check`. |
| `HANDOFF.md` | Compact cold-start handoff for fresh stateless sessions enforced by `handoff_check`. |
| `AGENTS.md` | Workspace invariants and balanced skill-scoping guidance for human and AI contributors. |
| `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, & GitHub Issues | Lean forward roadmap and archived milestone history. |
| `tests/` | Domain-organized unit, replay, schema, routing, boundary, adapter, and redaction tests. Algorithms use synthetic fixtures; live catalogs are checked through structural invariants. |

## Known Issues

- **Upstream cloud API instability:** Free and cloud API providers periodically return upstream HTTP 400 errors or timeouts (mitigated via 24-hour degraded-model cooldowns and cross-provider rotation, with ongoing tuning).
- **Small and free reviewer calibration:** Smaller or free reviewer models can rubber-stamp or over-reject outputs when explicit skill checklists are absent (actively calibrated via paired poisoned/clean reviewer canaries and matched-pair skill-lift telemetry).
- **Local vs. cloud latency profiles:** Local GPU and cloud inference latency profiles differ significantly (isolated via scope-split baselines, with cross-scope routing calibration ongoing).
- **Manual model graduation:** Newly discovered cloud models enter production routing after manual PR graduation into `catalogs/models/`.

## License

Licensed under the Apache License, Version 2.0 — see [LICENSE](LICENSE) for details.
