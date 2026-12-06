# mprovenAI Architecture

Authoritative architecture overview for mprovenAI. During Milestones 2 and 3 this document grew alongside `PLAN.md` and `GLOSSARY.md`; across Milestone 4, design specifications migrate here and into `catalogs/` so `PLAN.md` retires to a short pointer while this document and `docs/adr/` carry the enduring architecture record.

## System Invariants

- Every layer (deterministic checks, models, and humans) is assumed fallible; the architecture actively surfaces disagreement for review.
- Full statelessness across invocations — each call driven solely from a minimal **Ledger** projection and relying exclusively on its projected slice — is the explicit future goal; current incremental slices and deterministic stubs build step by step toward that target while keeping the **Ledger** on disk (`ledger/current.json`, shaped by `ledger/schema.json`) as the sole durable state.
- One **Harness** invocation produces one primary output matching a validated schema.
- **Deterministic gates** execute ahead of any model call and ahead of any state commit.
- Language in prompts, skills, and documentation uses positive framing; enforcement rules live in **Deterministic gates**.
- The core system stays multi-user and model-agnostic: per-user preferences live in isolated **User configuration**, and model or router identifiers appear solely as selectable catalog entries.

## Dynamic Catalog-Driven Harness Loop

`harness/harness.py` dynamically constructs its microstep execution sequence and bounded loop policy from the active profile in `catalogs/harnesses.json` (`load_harnesses_catalog`, `resolve_harness_profile`, `build_execution_sequence`). Missing or malformed harness catalog configurations fail closed with a structured `blocked` outcome while preserving the disk **Ledger** intact.

### Registered Execution Stages

Each profile declares an ordered `execution_stages` sequence (or derives one deterministically from profile attributes) composed from registered stages:

1. `load_state`: reconstruct active state solely from the local **Ledger** file (`load_state`).
2. `project_context`: resolve and validate the step **Skill** contract dynamically via `catalogs/skills.json` through `harness/skills.py` (starting with `skills/init-microstep.md`) and build a fresh, whitelisted slice and deterministic prompt via pure **Context projection** (`projection/project.py`).
3. `pre_call_gates`: run zero-token **Deterministic gates** verifying projected payload keys and rendered context satisfy history-isolation checks (`projected_payload_history_hits`, `conversation_history_hits`), positive-framing checks (`negative_framing_detector`), and stateless-drift checks (`stateful_drift_detector`).
4. `invoke_handler`: pass only the projected slice to an injectable `StepHandler` callable (defaulting to the deterministic stub `harness/handlers/init.py`).
5. `post_call_gates`: validate the candidate delta against `catalogs/schemas/step_decision.json` via `harness/validate.py` (`evaluate_step_decision`), verify positive framing, stateless drift, and history isolation on output text, and validate the resulting **Ledger** snapshot against `ledger/schema.json` (`validate_ledger_state`).
6. `human_approval_gate`: verify explicit approval via a caller-supplied `approval_callback` ahead of committing when enabled on the active profile.
7. `commit_state`: write the updated **Ledger** to a temporary file and replace `ledger/current.json` atomically so mid-step interruptions preserve the last committed state for clean replay.

Runtime stage-ordering validation guarantees that `load_state`, `project_context`, and `pre_call_gates` precede `invoke_handler`, and that `invoke_handler`, `post_call_gates`, and any configured `human_approval_gate` precede `commit_state`.

### Divergent Harness Profiles & Bounded Loops

`catalogs/harnesses.json` separates operational loops by profile without adding new architecture layers:

- **Dev harness** (`dev`, active default): `load_state -> project_context -> pre_call_gates -> invoke_handler -> post_call_gates -> commit_state` for local workspace development.
- **Prod harness** (`prod`): `load_state -> project_context -> pre_call_gates -> invoke_handler -> post_call_gates -> human_approval_gate -> commit_state`, requiring explicit approval ahead of every disk commit.
- Review harness (`ci_review`): `load_state -> project_context -> pre_call_gates -> invoke_handler -> post_call_gates`, returning a `reviewed` result with zero disk **Ledger** mutation.

`run_loop` executes repeated microsteps bounded directly by the active profile's `max_iterations`, `stop_conditions` (`ledger_phase_complete`, `review_checks_complete`, `deterministic_gate_blocked`, `human_approval_required`, `max_iterations_reached`), `loop_detection_threshold`, and `max_wall_clock_seconds`.

The **README reflection loop** (`harness/reflect_readme.py`) runs outside the main harness loop as a dedicated entry point consulting `catalogs/file_relationships.json` to refresh derived status in `README.md`.

## Stateless Agents & Disk Ledger

- Full statelessness across invocations is the explicit architectural goal: each future **Stateless agent** invocation receives one complete projected prompt and returns one schema-valid **Handoff** / step-decision payload driven solely by its projected **Ledger** slice. Current incremental slices (`projection/project.py`, `harness/validate.py`, and the deterministic stub `harness/handlers/init.py`) build progressively toward that live-model end-state.
- The **Ledger** on disk records `phase`, `open_questions`, `artifacts`, `attempt_counts`, and `audit_log` under `ledger/schema.json`.
- Only the **Harness** commits to the **Ledger** after `post_call_gates` (and any configured `human_approval_gate`) pass; blocked deltas preserve the existing committed **Ledger** intact.
- Every **Harness** and **Agent** inherits the seven living **Core skills** under `skills/core/` (`compact-handoff.md`, `glossary-compliance.md`, `one-primary-output.md`, `positive-framing.md`, `scope-to-projected-slice.md`, `source-of-truth-alignment.md`, `surface-disagreement.md`), loaded automatically for workspace sessions through root `AGENTS.md`.

## Deterministic Gates & Thin CI Runner

Zero-token checks verify inputs, outputs, workflows, and source-of-truth files ahead of any model call or commit:

- Runtime harness checks: `harness/gates.py` (`negative_framing_detector`, `stateful_drift_detector`, `conversation_history_hits`, `projected_payload_history_hits`, `structural_validator`, `build_gate_ratchet_record`, `gate_ratchet_check`, `evaluate_gate_ratchet`), `harness/skills.py` (`validate_skill_contract`, `validate_skill_contract_file`, `load_skill_summary`), and `harness/validate.py` (`validate_payload`, `build_step_decision`, `validate_step_decision`, `check_step_decision_text_gates`, `evaluate_step_decision`, `validate_ledger_state`).
- Shared local and CI gate runner: `harness/run_gates.py`, loading active gates defensively from `catalogs/gates.json` and failure rules from `catalogs/failures.json`, dynamically evaluating `regex_exclusion`, `schema_validation`, and `python_check` entries across declared target scopes in one pass covering framing, drift, **Handoff presence gate**, real `HANDOFF.md` **Handoff check**, catalog-driven skill-contract validation, catalog integrity, anti-hardcoding, **Domain-term check**, history checks, source-of-truth drift, **Same-commit source-of-truth check**, **PR metadata check**, **Failure-mode safeguard check**, **Output-format selection check**, **Multi-user agnostic check**, **Agnostic tooling check**, **Disagreeable harness check**, **Disagreeable crawl check**, **Multi-source pipeline check**, **Gate ratchet check**, and workflow guardrails (`ci_workflow_guardrail_check`).
- Thin CI runner invariant: `.github/workflows/gates.yml` acts solely as a minimal runner that installs dependencies and executes `python -m harness.run_gates` and `python -m unittest discover -s tests -v`. All check definitions and CI tools (including planned `gitleaks` and `codecov` entries) live in `catalogs/tools.json` and `catalogs/gates.json` as the single source of truth.
- Gate rollout rule: each new gate starts scoped to verified targets, and existing source-of-truth files pass before CI requires it.

## Catalogs as Data

Selectable options, rules, and relationships live as JSON data files under `catalogs/` (matching `catalogs/meta.json`) so options evolve through data updates:

- `catalogs/output_formats.json` (**Output formats catalog**): strict schema-validated (`catalogs/schemas/output_formats.json`) hard-bound recipient output formats (`state_of_union_card` for humans, `compact_ledger_delta` for machines) and parser policies (replacing legacy `catalogs/choice.json`).
- `catalogs/skills.json` (**Skills catalog**): strict schema-validated (`catalogs/schemas/skills.json`) registry of all seven **Core skills** and step **Skills** with file paths and step bindings consulted dynamically by `harness/skills.py`.
- `catalogs/tools.json` (**Tools catalog**): strict schema-validated (`catalogs/schemas/tools.json`) active and planned tools grouped by language-agnostic capability categories (`lint`, `type_check`, `dead_code`, `dependencies`, `secret_scanning`, `coverage`, `tracing`, `retry`, `contracts`, etc.).
- `catalogs/gates.json` (**Gates catalog**): strict schema-validated (`catalogs/schemas/gates.json`) active and planned **Deterministic gates** declaring `gate_type`, blocking behavior, `target_scope`, regex patterns or detector references, schema mappings, failure references, `command_template`, `on_fail_action`, and `max_gate_retries`.
- `catalogs/failures.json` (**Failure catalog**): strict schema-validated (`catalogs/schemas/failures.json`) active failure-mode safeguard rules and planned failure conditions evaluated dynamically by `harness/run_gates.py` (replacing legacy `catalogs/failure.json`).
- `catalogs/models.json` (**Models catalog**): strict schema-validated (`catalogs/schemas/models.json`) planned provider-agnostic model capability profiles, fallback chains, rate ceilings, and sampling bounds (keeping zero `"active"` model entries until live adapter activation).
- `catalogs/harnesses.json` (**Harnesses catalog**): strict schema-validated (`catalogs/schemas/harnesses.json`) harness variants (`dev`, `prod`, `ci_review`), dynamic `execution_stages`, environment isolation policies, loop bounds, and approval gates consumed dynamically by `harness/harness.py`.
- `catalogs/routers.json` (**Routers catalog**): strict schema-validated (`catalogs/schemas/routers.json`) deterministic-rules-first routing, optional **Coordination layer** entries (`litellm`, `langgraph`, `crewai`), and planned `council_reducer` rules.
- `catalogs/resilience.json` (**Resilience catalog**): strict schema-validated (`catalogs/schemas/resilience.json`) retry triggers, escalation sequences, error trace projection rules, and sampling adjustments.
- `catalogs/schemas/`: centralized strict Draft 2020-12 JSON schemas for core system catalogs (`roles.json`, `principles.json`, `input_formats.json`, `output_formats.json`, `failures.json`, `skills.json`, `tools.json`, `gates.json`, `memory.json`, `telemetry.json`, `models.json`, `harnesses.json`, `routers.json`, `resilience.json`) and step/card contracts (`step_decision.json`, `compact_ledger_delta.json`, `state_of_union_card.json`).
- `catalogs/principles.json` (**Principles catalog**): durable system design principles stored as data.
- `catalogs/secrets.json` (**Secrets catalog**): schema and reference metadata keeping actual credentials strictly outside public repositories.
- `catalogs/templates.json` (**Templates catalog**): structured templates catalog (pull request template active; remaining entries planned).
- `catalogs/file_relationships.json` (**File-relationship catalog**): source-to-target reflection rules consulted by `harness/reflect_readme.py`.
- `catalogs/meta.json` (**Catalog meta-description**): shared catalog schema expectations and JSON format convention.

## Layered Boundaries & Harness Variants

- Core (`harness/`, `ledger/`, `catalogs/schemas/`): **Ledger**, **Harness**, and **Deterministic gates** within the established layered structure.
- Skills (`skills/`, `skills/core/`): living markdown contracts inherited or selected by role.
- Projection (`projection/`): pure **Context projection** accepting skill metadata solely through explicit caller-supplied interfaces (`skill_names`, `skill_loader`).
- Adapters (planned `adapters/`): optional **Coordination layer**, secrets, model, and external-injection integrations isolated outside core imports.
- **Dev harness** modifies system definitions (`PLAN.md`, `GLOSSARY.md`, gates, skills, code); **Prod harness** operates inside those established rules for end users under explicit approval controls; review harnesses validate changes in read-only mode.

## Architecture Decision Records

Decisions meeting all three **ADR trigger criteria** (hard-to-reverse impact across modules or workflows, surprising behavior or scope, and a real trade-off across alternatives) are drafted under `docs/adr/`. A **Harness** or **Agent** may draft candidate ADR text; acceptance requires explicit approval under the **ADR human gate**. Automated ADR CI enforcement enters in Milestone 4.
