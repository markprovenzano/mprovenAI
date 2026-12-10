# mprovenAI

mprovenAI is building a **catalog-driven, RL-capable, stateless-leaning AI OS** designed to put reliable multi-agent capabilities in the hands of non-technical end users (`Prod harness`) while governing system development through deterministic zero-token checks (`Dev harness`).

Every layer — deterministic checks, models, and humans — is treated as fallible. Instead of embedding hardcoded prompts, model IDs, or fragile agent memory inside Python code, mprovenAI stores selectable capabilities in strict Draft 2020-12 JSON catalogs, runs pure context projection from an atomic disk Ledger, isolates external integrations under `adapters/`, and captures schema-validated RL trajectories for constrained future optimization.

## Current Status

<!-- BEGIN_REFLECT_STATUS -->
Derived from `catalogs/gates.json`: catalogs/gates.json (gates): 40 active, 11 planned (51 total).
<!-- END_REFLECT_STATUS -->

Refresh this derived status block anytime via `PYTHONPATH=src PYTHONUTF8=1 .venv/Scripts/python.exe -m mprovenAI.harness.reflect_readme` (configured by `catalogs/file_relationships.json`).

## Architectural Direction

### 1. Stateless-Leaning Execution & Disk Ledger
- **Stateless Agents**: Each model or handler invocation receives only a fresh, minimal projected context slice for the current microstep with zero conversation history or hidden in-agent memory.
- **Disk Ledger (`ledger/current.json`)**: The sole durable state on disk, shaped strictly by `catalogs/schemas/ledger.json` (`phase`, `open_questions`, `artifacts`, `attempt_counts`, `audit_log`, and optional bounded roadblocks). The Harness commits state atomically via temporary file replacement only after post-call deterministic gates and any required human approval pass.

### 2. Schema-Validated Catalogs as Single Source of Truth (`catalogs/` & `catalogs/schemas/`)
All runtime choices, guardrails, skills, models, routers, and roadmap slices live as declarative Draft 2020-12 JSON data validated on every commit by `catalog_integrity_check`:
- `catalogs/skills.json` — sole single source of truth for narrow universal **Core skills** (`compact-handoff`, `one-primary-output`, `positive-framing`, `scope-to-projected-slice`) and selectively scoped step, governance, and review skills (the legacy `skills/` directory is retired).
- `catalogs/models.json` & `catalogs/routers.json` — selectable provider-agnostic model capability profiles (local `ollama`, `vllm`, routed `litellm`, `openai_compatible`), transport and reachability parameters (`endpoint_url`, `upstream_model`, `api_path`, `health_paths`, `auth_header`, `auth_scheme`), quota policies, eval priors, deterministic rules, and counterfactual shadow-evaluation routers.
- `catalogs/harnesses.json`, `catalogs/input_formats.json`, `catalogs/output_formats.json`, `catalogs/resilience.json`, `catalogs/memory.json`, `catalogs/telemetry.json` — adaptive stage expansion/contraction policies, declarative `approval_policy`, pure projection profiles, bounded retry/circuit-breaker rules, selectable roadblock persistence modes, and RL trajectory export pipelines.
- `catalogs/gates.json`, `catalogs/failures.json`, `catalogs/tools.json`, `catalogs/secrets.json`, `catalogs/principles.json`, `catalogs/roles.json`, `catalogs/templates.json` — active and planned zero-token deterministic gates, failure safeguards, open-source tooling contracts, and abstract secret-store references.
- `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, & `catalogs/adrs.json` — lean forward-looking milestone roadmap, archived completed slice history, and catalog-backed ADR option/revisit registry synchronized with `docs/adr/`.

### 3. Adaptive Harness Loop & RL Readiness (`src/mprovenAI/`)
- **Pure Context Projection (`src/mprovenAI/projection/`)**: Accepts Ledger state, skill summaries, caller-supplied `catalogs/input_formats.json` profiles, bounded retry diagnostics, and text redactors solely through explicit interfaces with zero imports from `mprovenAI.harness`, `adapters`, or I/O and network stdlib modules (enforced by `module_boundary_check`).
- **Dynamic Harness (`src/mprovenAI/harness/`)**: Resolves active profiles from `catalogs/harnesses.json`, expands or contracts optional stages (`adversarial_review`, `gate_ratchet_review`, `human_approval_gate`, `emit_telemetry`) per goal complexity while locking core deterministic pre-call and post-call gates, evaluates catalog-driven routing (`routing.py`) with shadow-evaluation propensity logging, persists redacted `roadblock_record` events, and emits schema-valid `rl_trajectory_record` tuples (`catalogs/schemas/rl_trajectory_record.json`) for future offline bandits and constrained RL loops.

### 4. Isolated `adapters/` Boundary & `secret://` Resolution
- External model transports, multi-backend secret resolvers, guided walkthrough helpers, and telemetry exporters live strictly under `adapters/` outside `src/mprovenAI/`:
  - `adapters/contracts.py` defines pure-stdlib protocols (`ModelAdapter`, `SecretResolver`, `EnvSecretResolver`, `SecretResolverRegistry`, `TelemetryExporter`), redacting `SecretValue` wrappers, opaque `secret://<adapter_id>/<scope>/<key_name>` URI validation, and edge composition builders (`build_step_handler_from_adapter`, `build_fallback_step_handler`, `build_routed_step_handler`, `build_telemetry_callback`, `build_roadblock_callback`).
  - `adapters/secrets.py` provides `BitwardenSecretResolver` (preferred vault), `OsKeyringSecretResolver` (desktop fast path), `list_secret_backend_options`, and `build_default_secret_resolver_registry` governed declaratively by `catalogs/secrets.json`.
  - `adapters/onboarding.py` provides explicit Ollama readiness prompting (`assess_ollama_readiness`), non-technical walkthrough composition (`build_end_user_setup_walkthrough`), redacted secret/model readiness checks, and `build_live_execution_handler` (see the full Point A to Point B End-User Setup Walkthrough in `docs/architecture.md`).
  - `adapters/transport.py` provides `GenericCatalogModelAdapter`, a stdlib-only HTTP transport implementing `ModelAdapter` driven strictly by `catalogs/models.json` request metadata with zero hardcoded model names or routing choices.
- Core modules under `src/mprovenAI/` maintain zero imports from `adapters/` (verified by `module_boundary_check`), while `runtime_secret_redaction_gate` and `model_activation_gate` guard prompts, deltas, roadblocks, and telemetry against unredacted secrets and PII.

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

`pre-commit` runs `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, and the full catalog-driven `deterministic-gates` suite locally ahead of commit. GitHub Actions (`.github/workflows/gates.yml`) stays a thin runner executing Gitleaks, `mprovenAI.harness.run_gates`, `coverage` (`--fail-under=80`), and Codecov upload.

## Repository Map & Authoritative Sources

- `src/mprovenAI/` — installable core Python package (`harness/` loop, policy, routing, validation, gates; pure `projection/`).
- `adapters/` — isolated transport, secret-store, and telemetry adapter boundary outside `src/mprovenAI/`.
- `catalogs/` & `catalogs/schemas/` — strict Draft 2020-12 JSON catalogs and centralized schemas (including `catalogs/roadmap.json`, `catalogs/skills.json`, `catalogs/models.json`, `catalogs/routers.json`, and `catalogs/adrs.json`).
- `docs/architecture.md` & `docs/adr/` — enduring architecture specification and numbered Architecture Decision Records.
- `GLOSSARY.md` — authoritative repository domain language enforced by `domain_term_check`.
- `HANDOFF.md` — compact cold-start handoff for fresh stateless sessions enforced by `handoff_check`.
- `AGENTS.md` — workspace invariants and balanced skill-scoping guidance for human and AI contributors.
- `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, & GitHub Issues — lean forward roadmap and archived milestone history (`PLAN.md` is retired to a concise pointer).
- `tests/` — deterministic unit, replay, schema, routing, boundary, adapter, and redaction test suite.
