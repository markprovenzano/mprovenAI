# Skill: Init Microstep

- Skill ID: `init-microstep`
- Version: `1.0.0`
- Step: `init`
- Output Schema: `catalogs/schemas/step_decision.json`
- Inherited Core Skills: `compact-handoff`, `glossary-compliance`, `one-primary-output`, `positive-framing`, `scope-to-projected-slice`, `source-of-truth-alignment`, `surface-disagreement`

## Purpose
Advance the **Ledger** phase deterministically for the `init` microstep from a minimal projected slice and emit one schema-valid step decision with a compact **Handoff**.

## Context Projection Requirements
- Read only the projected `phase` field supplied in the **Context projection** slice.
- Preserve stateless execution driven solely by the projected **Ledger** slice with zero external side effects.
- Express all instructions, summaries, and status notes in positive framing.

## Output Contract
- Return one JSON object conforming to `catalogs/schemas/step_decision.json` (`phase_delta`, `artifacts_added`, `handoff_summary`, plus optional `decision_status` and `next_step`).
- Transition `INIT` to `INIT_COMPLETE`, `INIT_COMPLETE` to `COMPLETE`, and keep `COMPLETE` at `COMPLETE`.
- Provide a concise, non-blank affirmative `handoff_summary` covering outcome, artifacts, and next phase.

## Exit Condition
The microstep emits one schema-valid step decision that passes all pre-commit **Deterministic gates** and advances the **Ledger** atomically.
