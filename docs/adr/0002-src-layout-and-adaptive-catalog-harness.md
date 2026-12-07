# ADR 0002: Standard `src/mprovenAI/` Layout, Adaptive Goal-Driven Harness Loops, and Catalog-Backed Roadmap

- Status: Proposed (Candidate — awaiting **ADR human gate** approval)
- Date: 2026-12-06
- Scope: `pyproject.toml`, `src/mprovenAI/`, `catalogs/`, `catalogs/schemas/ledger.json`, `.github/workflows/gates.yml`, `PLAN.md`, `docs/architecture.md`

## ADR Trigger Criteria Assessment

This decision satisfies all three **ADR trigger criteria** recorded in `docs/architecture.md` and `GLOSSARY.md`:

1. Hard-to-reverse impact across modules or workflows: relocating Python packages into `src/mprovenAI/`, centralizing `ledger/schema.json` into `catalogs/schemas/ledger.json`, retiring `PLAN.md` to a concise pointer, and extending `harness.py` with goal-driven adaptive loops reshape every import path, CI command, and contributor entry point.
2. Surprising behavior or scope: the **Harness** loop expands and contracts execution stages and iteration bounds dynamically per goal while locking core deterministic gates (`pre_call_gates`, `post_call_gates`) ahead of future hardened ML/RL policy tuning, and previously deferred security/coverage/boundary checks activate immediately.
3. Real trade-off across alternatives: adopting `src/mprovenAI/` adds a one-level namespace prefix (`PYTHONPATH=src` or editable install `pip install -e .`) in exchange for packaging hygiene, import-shadowing protection, universal clarity across human and AI users, and clean isolation of future `adapters/`.

## Context

Through Milestone 4 Step 5, Python source modules lived in separate root directories (`harness/` and `projection/`), `ledger/schema.json` remained outside `catalogs/schemas/`, several schemas (`roles.json`, `input_formats.json`, `memory.json`, `telemetry.json`) lacked corresponding data files, `PLAN.md` carried overlapping prose alongside `docs/architecture.md`, and checks such as `gitleaks`, `codecov`, coverage thresholds, dependency checks, module-boundary checks, complexity caps, static security scanning, and ADR validation remained deferred.

## Candidate Decision

Adopt four coordinated structural upgrades in Milestone 4 Step 6:

1. Standard `src/mprovenAI/` Package Layout: relocate `harness/` and `projection/` under `src/mprovenAI/` with full `setuptools` packaging metadata in `pyproject.toml`, and centralize `ledger/schema.json` into `catalogs/schemas/ledger.json` so `catalogs/schemas/` holds every JSON schema while runtime `ledger/current.json` remains gitignored.
2. Goal-Driven Adaptive Harness Loops with Locked Safety Invariants: extend `src/mprovenAI/harness/harness.py` and `catalogs/harnesses.json` with an **Adaptive loop policy** (`adaptive_loop_policy`) and **RL tuning policy** (`rl_tuning`), enabling optional expansion stages (`adversarial_review`, `gate_ratchet_review`, `human_approval_gate`, `emit_telemetry`) and read-only/minimal contractions while strictly locking core pre/post-call deterministic gates.
3. Immediate Activation of Security, Coverage, Boundary, and ADR Checks: activate `gitleaks`, `coverage`, `codecov`, `secret_scan`, `lockfile_check`, `module_boundary_check`, `complexity_cap`, `static_security_scan`, `build_and_artifact_verification`, and `adr_presence_check` across `catalogs/tools.json`, `catalogs/gates.json`, `.github/workflows/gates.yml`, and `.pre-commit-config.yaml`.
4. Retire `PLAN.md` to a Concise Pointer: migrate all enduring invariants and planned enterprise guardrails into `docs/architecture.md` and strict schema-validated `catalogs/*.json` files while managing upcoming work via GitHub Issues.

## Alternatives Considered

### Option A: Standard `src/mprovenAI/` Layout + Adaptive Catalog Loop (Candidate Selection)
- Strengths: matches Python packaging best practices, eliminates root directory clutter, activates security and governance gates immediately, makes every catalog strictly schema-validated, and prepares clean trajectory reward hooks for future RL tuning.
- Trade-offs: requires updating all imports, CI commands, and handoff instructions to `mprovenAI.*`.

### Option B: Retain Flat Root `harness/` and `projection/` Packages
- Strengths: avoids touching import lines in existing tests.
- Trade-offs: leaves root directories scattered (`harness/`, `projection/`, `ledger/`), complicates packaging and clean `adapters/` isolation, and keeps `ledger/schema.json` split from `catalogs/schemas/`.

### Option C: Keep Security and Coverage Gates Deferred to a Later Milestone
- Strengths: minimal changes to CI YAML and `run_gates.py`.
- Trade-offs: leaves secret leaks, coverage regressions, import-boundary violations, and missing ADRs unchecked during active development.

## Consequences

- Local and CI invocations use `PYTHONPATH=src python -m mprovenAI.harness.run_gates` and `PYTHONPATH=src python -m unittest discover -s tests -v` (or `pip install -e .` ahead of direct module invocation).
- Every catalog file under `catalogs/*.json` validates against a strict Draft 2020-12 schema under `catalogs/schemas/`.
- Future RL/ML loops can consume structured `trajectory` outputs from `run_loop` while deterministic ordering constraints guarantee zero bypass of `pre_call_gates` or `post_call_gates`.
- Acceptance of this candidate **ADR** requires explicit human approval under the **ADR human gate** ahead of transitioning its status from `Proposed` to `Accepted`.

## Catalog-Backed Option Set

To keep harness profiles, routing rules, and resilience recovery modes dynamically selectable rather than locked to one static decision, `catalogs/adrs.json` (`adr_id: "0002"`, `review_disposition: "catalog_backed"`) maps this ADR topic to three strict Draft 2020-12 catalogs:

- **Harnesses catalog** (`catalogs/harnesses.json`, schema `catalogs/schemas/harnesses.json`): exposes `dev`, `prod`, `ci_review`, `crawling_review`, and `council_review` profiles linking loop topologies, approval policies, and roadblock persistence modes.
- **Routers catalog** (`catalogs/routers.json`, schema `catalogs/schemas/routers.json`): exposes `deterministic_rule_router`, `litellm`, `langgraph`, `crewai`, `council_reducer`, and `contextual_bandit_router`.
- **Resilience catalog** (`catalogs/resilience.json`, schema `catalogs/schemas/resilience.json`): exposes `deterministic_gate_block`, `schema_validation_retry`, `model_fallback_escalation`, `loop_halt_human_escalation`, `adversarial_disagreement_escalation`, and `idempotent_checkpoint_resume` with selectable pacing and live usage-update modes.
