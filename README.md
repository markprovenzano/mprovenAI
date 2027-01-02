# mprovenAI

> 🎧 **Prefer to listen?** Hear the 5-minute architecture overview on the [mprovenAI Listening Room](https://markprovenzano.github.io/markprovenzano/#audio-overview).

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![CI: gates-and-tests](https://github.com/markprovenzano/mprovenAI/actions/workflows/gates.yml/badge.svg?branch=main)](https://github.com/markprovenzano/mprovenAI/actions/workflows/gates.yml)
[![Coverage](https://img.shields.io/badge/Coverage-88.0%25-2ea44f.svg)](https://codecov.io/gh/markprovenzano/mprovenAI)
[![Release v0.1.0](https://img.shields.io/badge/Release-v0.1.0-2ea44f.svg)](https://github.com/markprovenzano/mprovenAI/releases/tag/v0.1.0)

**On this page:** [Three-Layer Architecture](#architectural-direction) · [Verify in 30 Seconds](#verify-locally-in-30-seconds-zero-api-keys-required) · [Current Status](#current-status) · [Active Architectural Ratchets](#active-architectural-ratchets) · [Unified CLI](#unified-cli-quick-reference) · [Repository Map](#repository-map--authoritative-sources) · [Known Issues](#known-issues)

Companion public repos: [markprovenzano/zero-token-gates](https://github.com/markprovenzano/zero-token-gates) · [markprovenzano/paired-canary-bench](https://github.com/markprovenzano/paired-canary-bench)

Multi-agent coding systems fail silently when prompt state drifts, one model grades its own work, and provider quotas or credentials bleed into core logic. **mprovenAI** solves this with a stateless, catalog-driven, RL-capable multi-model compute engine spanning local GPU and cloud pools. Every microstep projects a fresh minimal context slice from an atomic disk Ledger (`ledger/current.json`), executes cross-provider and cross-family Drafter-Checker verification, and enforces zero-token deterministic gates ahead of every model call and state commit.

Every layer — deterministic checks, models, and humans — is treated as fallible. Non-technical users operate inside the **Prod harness**, while the **Dev harness** applies identical deterministic guardrails to system, catalog, and gate changes.

## Architectural Direction

mprovenAI separates policy, pure deterministic execution, and external runtime I/O into three strict layers enforced by AST import gates (`module_boundary_check` and `adapter_layer_dag_gate`):

```mermaid
flowchart LR
    L1["Layer 1: Declarative Control Plane<br/>catalogs/ (Draft 2020-12 JSON schemas)"]
    L2["Layer 2: Pure Stateless Core<br/>src/mprovenAI/ (AST projection + harness + gates)"]
    L3["Layer 3: Isolated Runtime Adapters<br/>adapters/ (transport, SQLite quota, warehouse, sandbox, drain)"]
    Ledger["Atomic Disk Ledger<br/>ledger/current.json + Redacted RL Traces"]

    L1 -->|"Models, Routers, Skills, Gates"| L2
    L2 -->|"Pure Slices & Gate Verdicts"| L3
    L3 -->|"Cross-Family Drafter + Checker"| L2
    L2 -->|"Atomic Post-Gate Commit"| Ledger
    Ledger -. "Empirical Telemetry & Beta-Binomial Routing" .-> L3
```

| Layer | Location | Guarantee |
| :--- | :--- | :--- |
| **Layer 1: Declarative Control Plane** | `catalogs/` & `catalogs/schemas/` | All models, routers, loop topologies, harnesses, skills, tools, provider quotas, and gates live as Draft 2020-12 schema-validated JSON shards (`<= 500` lines per operational shard). |
| **Layer 2: Pure Stateless Core** | `src/mprovenAI/` | Zero `adapters/` or outbound network imports. Houses pure AST context projection (`projection/` — AST repo map and symbol-scoped slicing), adaptive harness loops (`harness/loop/`), catalog routing with shadow evaluation (`harness/routing_engine/`), and zero-token deterministic gates (`harness/gate_runners/`, `code_check_rules/`, `architecture_checks/`). |
| **Layer 3: Isolated Runtime Adapters** | `adapters/` | Edge-only `secret://` credential resolution behind redacting `SecretValue` wrappers, stdlib HTTP transport, WAL-mode SQLite quota engine, Kimball star-schema eval warehouse, workspace-confined sandboxed tools, autonomous dogfood builder, and offline drain scheduler. |

## Verify Locally in 30 Seconds (Zero API Keys Required)

Every deterministic gate, offline behavioral invariant, and golden trajectory runs locally in a clean `.venv` with zero API keys and zero network calls.

### Windows PowerShell

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e . --group dev
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = "src"

.venv\Scripts\python.exe -m mprovenAI.harness.run_gates
.venv\Scripts\python.exe -m adapters.runtime_invariants
.venv\Scripts\python.exe -m adapters.eval_sweep --golden-trajectories --split all
```

### POSIX Shells (Linux / macOS)

```bash
python3 -m venv .venv
.venv/bin/pip install -e . --group dev
export PYTHONUTF8=1
export PYTHONPATH=src

.venv/bin/python -m mprovenAI.harness.run_gates
.venv/bin/python -m adapters.runtime_invariants
.venv/bin/python -m adapters.eval_sweep --golden-trajectories --split all
```

What those three commands verify:

1. `python -m mprovenAI.harness.run_gates` — executes all active zero-token deterministic gates (Draft 2020-12 schemas, purity/import boundaries, secret scanning, McCabe complexity, function-length and adapter DAG ratchets, live AST wiring contracts, and positive framing).
2. `python -m adapters.runtime_invariants` — executes 5 offline, edge-mocked, `:memory:` SQLite behavioral contracts (secret override propagation, checker-fault isolation, distinct-family local fallback, session budget settling and cooperative cutoff, and zero-cost discovery hygiene) in under 1 second.
3. `python -m adapters.eval_sweep --golden-trajectories --split all` — verifies 11/11 deterministic full-run trajectory contracts with `Catalogs mutated: False`.

For full pre-PR verification (gates + sharded `unittest` with `>= 80%` coverage + `ruff`, `mypy`, `vulture`, `deptry`), run `.\scripts\run_quiet_checks.ps1` (or `.venv/bin/python scripts/quiet_checks.py`) and `pre-commit run --all-files`.

## Current Status

<!-- BEGIN_REFLECT_STATUS -->
Derived from `catalogs/gates.json`: catalogs/gates.json (gates): 52 active, 11 planned (63 total).
Derived from `docs/public_snapshot.json` (`v0.1.0`, commit `c57ecf7`): 52/63 active gates, 853 unit tests, 88.0% coverage, 11/11 golden trajectories, 2/2 gate-ratchet canaries promotable, 1,366 verified eval runs.
<!-- END_REFLECT_STATUS -->

Refresh this derived status block anytime via `PYTHONPATH=src PYTHONUTF8=1 .venv/Scripts/python.exe -m mprovenAI.harness.reflect_readme` (reading `catalogs/gates.json` and `docs/public_snapshot.json` via `catalogs/file_relationships.json`).

## Active Architectural Ratchets

Rather than hiding legacy technical debt or forcing artificial file fragmentation, mprovenAI measures real structural debt in CI and ratchets it strictly downward via [`catalogs/gates/05_architecture_ratchets.json`](catalogs/gates/05_architecture_ratchets.json):

- **Complexity & Function Discipline:** McCabe cyclomatic complexity `<= 10` (`complexity_cap`), a strict `<= 60`-line cap on all newly added functions with legacy oversized functions locked in a non-increasing per-function baseline (`function_length_ratchet_gate`), and an industry-standard `1,000`-line God-file backstop (`max_file_lines = 1000`, aligned with pylint C0302 / SonarQube).
- **One-Way Adapter Layer DAG & Cycle Ratchet (`adapter_layer_dag_gate`):** Enforces explicit `adapters/` layers (`0..7`), tracks legacy upward edges and the current inter-package cycle via Tarjan SCC so zero new upward edges or cycle members can enter, and locks `# noqa: PLC0415` lazy imports under a non-increasing ceiling.
- **Clean-State Refactor Progress:** `adapters/drain/` sits at Layer 6 in cohesive nested subpackages (`planning/`, `execution/`, `reporting/`) with Layers 0–2 cycle-free, `adapters/model_check_parts/` is consolidated to 19 cohesive modules, and `adapters/eval_parts/` is organized into six nested bounded subpackages (`benchmarks/`, `canaries/`, `scheduling/`, `execution/`, `faults/`, `scoring/`, each `<= 10` modules) under the `25`-module junk-drawer backstop in `package_sprawl_and_doc_budget_gate` with zero `model_check_parts -> eval_parts` upward edges.

## Unified CLI Quick Reference

All operational workflows run through `python -m adapters.cli` (defaulting to read-only or dry-run until `--apply` or `--publish` is passed):

| Command | Purpose |
| :--- | :--- |
| `python -m adapters.cli doctor [--compute-cloud] [--quota]` | Probe local Ollama/workstation runtimes, secret backends, cloud `/models` caches, outage watchlist, live compute-cloud headroom, and SQLite quota windows. |
| `python -m adapters.cli check "<prompt>"` | Run one unpinned cross-provider, cross-family drafter and `AuditVerdict` checker pass through deterministic gates. |
| `python -m adapters.cli drain [--for 8h \| --until-reset] [--dry-run]` | Execute expiring-quota-first cloud calibration waves and continuous local GPU blocks with reset-proportional pacing and Morning Brief reports. |
| `python -m adapters.cli discover-trending [--known-fit-only]` | Scout trending open-weight models across Hugging Face, Ollama, and OpenRouter ranked by confirmed local VRAM fit (read-only). |
| `python -m adapters.cli scout-oss --repo <owner/repo>` | Assess open-source repositories and manifests for SPDX license fit, untrusted prompt-injection/secret safety, and dry-run tool previews. |
| `python -m adapters.cli onboard-model --from-warehouse [--apply --open-pr]` | Preview or self-graduate verified, live-available warehouse chat models with 3NF companions, gate rollback, and human-reviewed PR handoff. |
| `python -m adapters.cli build "<task>" [--dry-run]` | Run the sandboxed dogfood builder loop with whole-line surgical patches, AST claim verification, and cross-model diff review. |
| `python -m adapters.cli maintain [--apply]` | Propose recency-scoped model-health pause updates and surface read-only local Ollama roster hygiene advisories. |
| `python -m adapters.cli triage [--from-gdoc] [--publish]` | Classify raw intake notes, stage checker-approved planned catalog batches, and optionally publish a PR. |

## Repository Map & Authoritative Sources

| Path | Role |
| :--- | :--- |
| [`docs/architecture.md`](docs/architecture.md) | Enduring architecture specification, execution stages, code-quality philosophy, and Point A to Point B setup walkthrough. |
| [`docs/adapters-reference.md`](docs/adapters-reference.md) | Layer-grouped table reference for every isolated package and CLI entrypoint under `adapters/`. |
| [`docs/catalogs-and-ingestion.md`](docs/catalogs-and-ingestion.md) | Grouped catalog registry map and `"planned"`-first candidate ingestion procedure. |
| [`GLOSSARY.md`](GLOSSARY.md) | Authoritative repository domain language enforced by `domain_term_check`. |
| [`HANDOFF.md`](HANDOFF.md) | Compact cold-start handoff for stateless sessions enforced by `handoff_check`. |
| [`AGENTS.md`](AGENTS.md) | Workspace invariants and balanced skill-scoping contract for human and AI contributors. |
| `src/mprovenAI/` | Installable pure core (`projection/` AST repo map & symbol slicing; `harness/` adaptive loop, routing, and deterministic gates). |
| `adapters/` | Isolated transport, secret stores, SQLite quota engine, eval warehouse, sandbox, dogfood builder, and runtime invariants. |
| `catalogs/` & `catalogs/schemas/` | Strict Draft 2020-12 JSON catalogs (`catalogs/roadmap.json`, `catalogs/roadmap_completed/`, `catalogs/gates/`, `catalogs/models/`, `catalogs/skills/`, `catalogs/routers.json`). |
| `tests/` | Domain-organized unit, replay, schema, routing, boundary, adapter, and redaction suites using synthetic fixtures and structural catalog invariants. |

## Known Issues

- **Upstream cloud API instability:** Free and cloud API providers periodically return upstream HTTP 400 errors or timeouts (mitigated via 24-hour degraded-model cooldowns and cross-provider rotation, with ongoing tuning).
- **Small and free reviewer calibration:** Smaller or free reviewer models can rubber-stamp or over-reject outputs when explicit skill checklists are absent (actively calibrated via paired poisoned/clean reviewer canaries and matched-pair skill-lift telemetry).
- **Local vs. cloud latency profiles:** Local GPU and cloud inference latency profiles differ significantly (isolated via scope-split baselines, with cross-scope routing calibration ongoing).
- **Manual model graduation:** Newly discovered cloud models enter production routing after human-approved PR graduation into `catalogs/models/`.

## License

Licensed under the Apache License, Version 2.0 — see [LICENSE](LICENSE) for details.
