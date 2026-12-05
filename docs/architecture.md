# mprovenAI Architecture

Authoritative architecture overview for mprovenAI. During Milestones 2 and 3 this document grows alongside `PLAN.md` and `GLOSSARY.md`; at Milestone 4 `PLAN.md` retires to a short pointer and this document plus `docs/adr/` carry the enduring architecture record.

## System Invariants

- Every layer (deterministic checks, models, and humans) is assumed fallible; the architecture actively surfaces disagreement for review.
- Full statelessness across invocations — each call driven solely from a minimal **Ledger** projection and relying exclusively on its projected slice — is the explicit future goal; current incremental slices and deterministic stubs build step by step toward that target while keeping the **Ledger** on disk (`ledger/current.json`, shaped by `ledger/schema.json`) as the sole durable state.
- One **Harness** invocation produces one primary output matching a validated schema.
- **Deterministic gates** execute ahead of any model call and ahead of any state commit.
- Language in prompts, skills, and documentation uses positive framing; enforcement rules live in **Deterministic gates**.
- The core system stays multi-user and model-agnostic: per-user preferences live in isolated **User configuration**, and model or router identifiers appear solely as selectable catalog entries.

## Single 6-Step Harness Loop

`harness/harness.py` drives every microstep through one synchronous 6-step loop covering dry-run handlers, future model calls, PR reviews, WebUI turns, and external inputs:

1. Load state: reconstruct active state solely from the local **Ledger** file (`load_state`).
2. Project minimal context: resolve and validate the step **Skill** contract through `harness/skills.py` (starting with `skills/init-microstep.md`) and build a fresh, whitelisted slice and deterministic prompt via pure **Context projection** (`projection/project.py`), passing only approved **Ledger** fields and explicit caller-supplied skill interfaces.
3. Run pre-call **Deterministic gates**: verify projected payload keys and rendered context satisfy history-isolation checks (`projected_payload_history_hits`, `conversation_history_hits`), positive-framing checks (`negative_framing_detector`), and stateless-drift checks (`stateful_drift_detector`).
4. Invoke narrow handler or **Stateless agent**: pass only the projected slice to an injectable `StepHandler` callable (defaulting to the deterministic stub `harness/handlers/init.py`, enabling stateless single-model adapters in Milestone 3 while keeping the existing layered boundaries unchanged).
5. Validate proposed delta and next **Ledger** state: check the candidate payload against `schemas/step_decision.json` via `harness/validate.py` (`validate_step_decision`, delegating required-key checks to `harness/gates.py:structural_validator`), verify positive framing, stateless drift, and history isolation on output text, and validate the resulting **Ledger** snapshot against `ledger/schema.json` (`validate_ledger_state`).
6. Commit atomically to disk: write the updated **Ledger** to a temporary file and replace `ledger/current.json` atomically so mid-step interruptions preserve the last committed state for clean replay.

The **README reflection loop** (`harness/reflect_readme.py`) runs outside the 6-step loop as a dedicated entry point consulting `catalogs/file_relationships.json` to refresh derived status in `README.md`.

## Stateless Agents & Disk Ledger

- Full statelessness across invocations is the explicit architectural goal: each future **Stateless agent** invocation receives one complete projected prompt and returns one schema-valid **Handoff** / step-decision payload driven solely by its projected **Ledger** slice. Current incremental slices (`projection/project.py`, `harness/validate.py`, and the deterministic stub `harness/handlers/init.py`) build progressively toward that live-model end-state.
- The **Ledger** on disk records `phase`, `open_questions`, `artifacts`, `attempt_counts`, and `audit_log` under `ledger/schema.json`.
- Only the **Harness** commits to the **Ledger** after step 5 validation passes; blocked deltas preserve the existing committed **Ledger** intact.
- Every **Harness** and **Agent** inherits the seven living **Core skills** under `skills/core/` (`compact-handoff.md`, `glossary-compliance.md`, `one-primary-output.md`, `positive-framing.md`, `scope-to-projected-slice.md`, `source-of-truth-alignment.md`, `surface-disagreement.md`), loaded automatically for workspace sessions through root `AGENTS.md`.

## Deterministic Gates

Zero-token checks verify inputs, outputs, and source-of-truth files ahead of any model call or commit:

- Runtime harness checks: `harness/gates.py` (`negative_framing_detector`, `stateful_drift_detector`, `conversation_history_hits`, `projected_payload_history_hits`, `structural_validator`, `build_gate_ratchet_record`, `gate_ratchet_check`, `evaluate_gate_ratchet`), `harness/skills.py` (`validate_skill_contract`, `validate_skill_contract_file`, `load_skill_summary`), and `harness/validate.py` (`validate_payload`, `build_step_decision`, `validate_step_decision`, `check_step_decision_text_gates`, `evaluate_step_decision`, `validate_ledger_state`).
- Shared local and CI gate runner: `harness/run_gates.py`, evaluating all checkers in one pass across `PLAN.md`, `GLOSSARY.md`, `HANDOFF.md`, `docs/architecture.md`, `docs/adr/*.md`, `skills/core/*.md`, `skills/*.md`, and `catalogs/*.json`, covering framing, drift, **Handoff presence gate**, real `HANDOFF.md` **Handoff check**, skill-contract validation, catalog integrity, anti-hardcoding, **Domain-term check**, history checks, source-of-truth drift, same-commit source-of-truth check, PR metadata check, failure-mode safeguard check, output-format selection check, multi-user agnostic check, agnostic tooling check, disagreeable harness check, disagreeable crawl check, multi-source pipeline check, and **Gate ratchet check**.
- Gate rollout rule: each new gate starts scoped to verified targets, and existing source-of-truth files pass before CI requires it.

## Catalogs as Data

Selectable options, rules, and relationships live as JSON data files under `catalogs/` (matching `catalogs/meta.json`) so options evolve through data updates:

- `catalogs/input_formats.json` (**Input formats catalog**): Allowed structures for incoming data ingestion.
- `catalogs/output_formats.json` (**Output formats catalog**): Hard-bound Milestone 0 output formats (`state_of_union_card` for humans, `compact_ledger_delta` for machines).
- `catalogs/harnesses.json` (**Harnesses catalog**): Execution loop variants (`dev`, `prod`).
- `catalogs/models.json` (**Models catalog**): Selectable endpoints and usage limits (planned for Milestone 5).
- `catalogs/roles.json` (**Roles catalog**): Agent personas mapped to specific workflows and checks (planned).
- `catalogs/checks.json` (**Checks catalog**): Rules mapped to specific agent roles (planned).
- `catalogs/tools.json` (**Tools catalog**): Language-agnostic tool contracts (`lint`, `type_check`, `dead_code`, `dependencies`, etc.) and active or planned implementations.
- `catalogs/failure.json` (**Failure catalog**): Known failure conditions consulted by **Deterministic gates**.
- `catalogs/principles.json` (**Principles catalog**): Durable system design principles stored as data.
- `catalogs/secrets.json` (**Secrets catalog**): Schema and reference metadata keeping actual credentials strictly outside public repositories.
- `catalogs/templates.json` (**Templates catalog**): Structured templates catalog (pull request template active; remaining entries planned).
- `catalogs/file_relationships.json` (**File-relationship catalog**): Source-to-target reflection rules consulted by `harness/reflect_readme.py`.
- `catalogs/meta.json` (**Catalog meta-description**): Shared catalog schema expectations and JSON format convention.

## Layered Boundaries & Harness Variants

- Core (`harness/`, `ledger/`, `schemas/`): **Ledger**, **Harness**, and **Deterministic gates** within the established layered structure.
- Skills (`skills/`, `skills/core/`): Living markdown contracts inherited or selected by role.
- Projection (`projection/`): Pure **Context projection** accepting skill metadata solely through explicit caller-supplied interfaces (`skill_names`, `skill_loader`).
- Adapters (planned `adapters/`): Optional **Coordination layer**, secrets, model, and external-injection integrations isolated outside core imports.
- **Dev harness** modifies system definitions (`PLAN.md`, `GLOSSARY.md`, gates, skills, code); **Prod harness** operates inside those established rules for end users.

## Architecture Decision Records

Decisions meeting all three **ADR trigger criteria** (hard-to-reverse impact across modules or workflows, surprising behavior or scope, and a real trade-off across alternatives) are drafted under `docs/adr/`. A **Harness** or **Agent** may draft candidate ADR text; acceptance requires explicit approval under the **ADR human gate**. Automated ADR CI enforcement enters in Milestone 4.