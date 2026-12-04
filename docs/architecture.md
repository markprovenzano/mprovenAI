# mprovenAI Architecture

Authoritative architecture overview for mprovenAI. During Milestones 2 and 3 this document grows alongside `PLAN.md` and `GLOSSARY.md`; at Milestone 4 `PLAN.md` retires to a short pointer and this document plus `docs/adr/` carry the enduring architecture record.

## System Invariants

- Every layer (deterministic checks, models, and humans) is assumed fallible; the architecture surfaces disagreement rather than assuming consensus.
- **Agents** stay stateless; the **Ledger** on disk (`ledger/current.json`, shaped by `ledger/schema.json`) is the sole durable state.
- One **Harness** invocation produces one primary output matching a validated schema.
- **Deterministic gates** run before any model call and before any state commit.
- Language in prompts, skills, and documentation uses positive framing; negative constraints live in **Deterministic gates**.
- The core system stays multi-user and model-agnostic: per-user preferences live in isolated **User configuration**, and model or router identifiers appear only as selectable catalog entries.

## Single 6-Step Harness Loop

`harness/harness.py` drives every microstep through one synchronous 6-step loop covering dry-run handlers, future model calls, PR reviews, WebUI turns, and external inputs:

1. Load state: reconstruct active state solely from the local **Ledger** file (`load_state`).
2. Project minimal context: build a fresh, whitelisted slice and deterministic prompt via pure **Context projection** (`projection/project.py`), excluding raw history keys and `audit_log`.
3. Run pre-call **Deterministic gates**: verify projected context is free of history markers (`conversation_history_hits`) and negative framing (`negative_framing_detector`).
4. Invoke narrow handler or **Stateless agent**: pass only the projected slice (currently the deterministic stub `harness/handlers/init.py`).
5. Validate proposed delta: check the candidate payload against `schemas/step_decision.json` via `harness/validate.py` (`validate_step_decision`, delegating required-key checks to `harness/gates.py:structural_validator`) and verify positive framing on `handoff_summary`.
6. Commit atomically to disk: write the updated **Ledger** to a temporary file and replace `ledger/current.json` atomically so mid-step interruptions preserve the last committed state for clean replay.

The **README reflection loop** (`harness/reflect_readme.py`) runs outside the 6-step loop as a dedicated entry point consulting `catalogs/file_relationships.json` to refresh derived status in `README.md`.

## Stateless Agents & Disk Ledger

- A **Stateless agent** receives one complete projected prompt and returns one schema-valid **Handoff** / step-decision payload with zero retained memory across invocations.
- The **Ledger** on disk records `phase`, `open_questions`, `artifacts`, `attempt_counts`, and `audit_log` under `ledger/schema.json`.
- Only the **Harness** commits to the **Ledger** after step 5 validation passes; blocked deltas leave the persisted **Ledger** untouched.
- Every **Harness** and **Agent** inherits the seven living **Core skills** under `skills/core/` (`compact-handoff.md`, `glossary-compliance.md`, `one-primary-output.md`, `positive-framing.md`, `scope-to-projected-slice.md`, `source-of-truth-alignment.md`, `surface-disagreement.md`), loaded automatically for workspace sessions through root `AGENTS.md`.

## Deterministic Gates

Zero-token checks protect inputs, outputs, and source-of-truth files before any model call or commit:

- Runtime harness checks: `harness/gates.py` (`negative_framing_detector`, `stateful_drift_detector`, `structural_validator`) and `harness/validate.py` (`validate_payload`, `validate_step_decision`).
- Shared local and CI gate runner: `harness/run_gates.py`, covering framing, drift, **Handoff presence gate**, anti-hardcoding, **Domain-term check**, history checks, source-of-truth drift, **Same-commit source-of-truth check**, **PR metadata check**, **Handoff check**, **Failure-mode safeguard check**, **Output-format selection check**, **Multi-user agnostic check**, **Agnostic tooling check**, **Disagreeable harness check**, **Disagreeable crawl check**, and **Multi-source pipeline check**.
- Gate rollout rule: each new gate starts scoped to verified targets and existing source-of-truth files pass before CI requires it.

## Catalogs as Data

Selectable options, rules, and relationships live as JSON data files under `catalogs/` (matching `catalogs/meta.json`) so options evolve without code rewrites:

- `catalogs/choice.json` (**Choice catalog**): hard-bound Milestone 0 output formats (`state_of_union_card` for humans, `compact_ledger_delta` for machines), harness variants (`dev`, `prod`), optional **Coordination layer** entries (`litellm`, `langgraph`, `crewai`), and `"models": []` until a live model adapter milestone activates model selection.
- `catalogs/tools.json` (**Tools catalog**): language-agnostic tool contracts (`lint`, `type_check`, `dead_code`, `dependencies`, etc.) and active/planned implementations.
- `catalogs/failure.json` (**Failure catalog**): known failure conditions consulted by **Deterministic gates**.
- `catalogs/principles.json` (**Principles catalog**): durable system design principles stored as data.
- `catalogs/secrets.json` (**Secrets catalog**): schema/reference metadata keeping actual credentials strictly outside public repositories.
- `catalogs/templates.json` (**Templates catalog**): structured templates catalog (pull request template active; remaining entries planned).
- `catalogs/file_relationships.json` (**File-relationship catalog**): source-to-target reflection rules consulted by `harness/reflect_readme.py`.
- `catalogs/meta.json` (**Catalog meta-description**): shared catalog schema expectations and JSON format convention.

## Layered Boundaries & Harness Variants

- Core (`harness/`, `ledger/`, `schemas/`): **Ledger**, **Harness**, and **Deterministic gates**.
- Skills (`skills/`, `skills/core/`): living markdown contracts inherited or selected by role.
- Projection (`projection/`): pure **Context projection** accepting skill metadata only through explicit caller-supplied interfaces (`skill_names`, `skill_loader`).
- Adapters (planned `adapters/`): optional **Coordination layer**, secrets, model, and external-injection integrations kept strictly outside core imports.
- **Dev harness** modifies system definitions (`PLAN.md`, `GLOSSARY.md`, gates, skills, code); **Prod harness** operates inside those established rules for end users.

## Architecture Decision Records

Decisions meeting all three **ADR trigger criteria** (hard-to-reverse impact across modules or workflows, surprising behavior or scope, and a real trade-off across alternatives) are drafted under `docs/adr/`. A **Harness** or **Agent** may draft candidate ADR text; acceptance requires explicit approval under the **ADR human gate**. Automated ADR CI enforcement enters in Milestone 4.
