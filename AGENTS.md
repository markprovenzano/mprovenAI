---
description: Workspace rules for mprovenAI — loads source-of-truth guidance and all seven Core skills under skills/core/ automatically on every new conversation.
---

# mprovenAI Workspace Rules

Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, and `PLAN.md` (pointer to `catalogs/` and GitHub Issues) first on every new conversation as the authoritative source of truth on disk.

## Core Invariants

- Drive the **Harness** execution sequence dynamically from `catalogs/harnesses.json` (with goal-adaptive expansion/contraction and locked deterministic gate invariants) while keeping zero new architecture layers.
- Keep **Agents** stateless; the **Ledger** on disk (`ledger/current.json`, shaped by `catalogs/schemas/ledger.json`) is the sole durable state.
- Keep core Python modules organized under `src/mprovenAI/` (`harness/` and `projection/`) respecting layered import boundaries enforced by `module_boundary_check`.
- Place model names and router names strictly as selectable, schema-validated entries in `catalogs/models.json` and `catalogs/routers.json` rather than hardcoding model or routing choices in Python.
- Keep catalogs as the source of truth and remove superseded legacy files or mechanisms in the same change when a catalog replaces them.
- Update `docs/architecture.md`, `catalogs/`, and `GLOSSARY.md` in the same change whenever introducing a new domain term or workspace file.
- Use positive framing in instructions, prompts, catalogs, and outputs; negative constraints live in **Deterministic gates**.
- Run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of finishing local work, and report verified local checks separately from pending remote CI checks.

## Core Skills (Inherited Automatically)

Every **Harness** and **Agent** inherits the seven living **Core skills** in place under `skills/core/`:

- @[Compact Handoff](skills/core/compact-handoff.md)
- @[Glossary Compliance](skills/core/glossary-compliance.md)
- @[One Primary Output](skills/core/one-primary-output.md)
- @[Positive Framing](skills/core/positive-framing.md)
- @[Scope to Projected Slice](skills/core/scope-to-projected-slice.md)
- @[Source-of-Truth Alignment](skills/core/source-of-truth-alignment.md)
- @[Surface Disagreement](skills/core/surface-disagreement.md)
