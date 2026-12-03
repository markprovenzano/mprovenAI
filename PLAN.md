# mprovenAI Plan

Single source of truth for what we build and in what order. Files and directories are created only when a milestone requires them. The **GLOSSARY.md** must be updated in the same commit whenever a new term is introduced or an existing term changes.

## Milestone 0 — Foundations (current)

- [x] Create repository
- [x] Write teaching **GLOSSARY.md**
- [x] Write this plan
- [ ] Add CI that fails if a new term appears in code or docs that is not defined in **GLOSSARY.md**
- [ ] Add CI that fails if any **Agent** prompt contains raw conversation history

## Milestone 1 — Deterministic Ledger + Harness (no LLM)

Goal: a pure synchronous loop can walk a dummy state from INIT to COMPLETE with full crash-recovery replayability.

Files to create (in order):
1. `ledger/schema.json` — canonical state schema
2. `harness/runner.py` — microstep runner that reads state, calls a handler, validates delta, commits
3. `harness/handlers/init.py` — dummy handler
4. `tests/test_replay.py` — crash-recovery test

Exit condition: runner can be killed at any point and resume from the last committed **Ledger** state.

## Milestone 2 — Context Projection + Schema Validation

Goal: every **Agent** call receives only a projected context and must return a schema-valid payload.

Files to create:
1. `projection/project.py` — pure `project_context(state, step_name)` function
2. `schemas/step_decision.json` — first typed output schema
3. `harness/validate.py` — rejects non-schema-compliant responses

## Milestone 3 — First Skill + Single-Model Loop

Goal: one real **Skill** (grill-me style) drives a single model through a complete microstep under the **Harness**.

## Later milestones

- Multi-model **Council** for high-leverage steps
- Human escalation + rule ratchet
- Personal harness vs end-user product split
- Live cost/time estimates
- Skill catalog with ranking and suggestion

All future files must be listed here before they are created. Any new domain term must land in **GLOSSARY.md** in the same PR.
