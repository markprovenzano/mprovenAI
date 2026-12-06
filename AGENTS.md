---
description: Workspace rules for mprovenAI — loads source-of-truth guidance and all seven Core skills under skills/core/ automatically on every new conversation.
---

# mprovenAI Workspace Rules

Read `PLAN.md`, `GLOSSARY.md`, and `HANDOFF.md` first on every new conversation as the authoritative source of truth on disk.

## Core Invariants

- Drive the **Harness** execution sequence dynamically from `catalogs/harnesses.json` while keeping zero new architecture layers.
- Keep **Agents** stateless; the **Ledger** on disk is the only durable state.
- Keep zero `"active"` model entries in `catalogs/models.json` until a live adapter milestone activates model selection; place model names and router names only as selectable entries in catalogs.
- Keep catalogs as the source of truth and remove superseded legacy files or mechanisms in the same change when a catalog replaces them.
- Update `PLAN.md` and `GLOSSARY.md` in the same change whenever introducing a new domain term or workspace file.
- Use positive framing in instructions, prompts, and outputs; negative constraints live in **Deterministic gates**.
- Run `PYTHONUTF8=1 python -m harness.run_gates` and `python -m unittest discover -s tests -v` before finishing local work, and report verified local checks separately from pending remote CI checks.

## Core Skills (Inherited Automatically)

Every **Harness** and **Agent** inherits the seven living **Core skills** in place under `skills/core/`:

- @[Compact Handoff](skills/core/compact-handoff.md)
- @[Glossary Compliance](skills/core/glossary-compliance.md)
- @[One Primary Output](skills/core/one-primary-output.md)
- @[Positive Framing](skills/core/positive-framing.md)
- @[Scope to Projected Slice](skills/core/scope-to-projected-slice.md)
- @[Source-of-Truth Alignment](skills/core/source-of-truth-alignment.md)
- @[Surface Disagreement](skills/core/surface-disagreement.md)
