---
description: Workspace rules for mprovenAI — loads authoritative source-of-truth guidance and references catalogs/skills.json as the single source of truth for Core skills and scoped step skills.
---

# mprovenAI Workspace Rules

Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, and `PLAN.md` (pointer to `catalogs/` and GitHub Issues) first on every new conversation as the authoritative source of truth on disk.

## Core Invariants

- Drive the **Harness** execution sequence dynamically from `catalogs/harnesses.json` (with goal-adaptive expansion/contraction and locked deterministic gate invariants) while keeping zero new architecture layers.
- Keep **Agents** stateless; the **Ledger** on disk (`ledger/current.json`, shaped by `catalogs/schemas/ledger.json`) is the sole durable state.
- Keep core Python modules organized under `src/mprovenAI/` (`harness/` and `projection/`) and isolated adapter contracts under `adapters/` respecting layered import boundaries enforced by `module_boundary_check`.
- Place model names and router names strictly as selectable, schema-validated entries in `catalogs/models.json` and `catalogs/routers.json` rather than hardcoding model or routing choices in Python.
- Keep catalogs as the single source of truth and remove superseded legacy files or mechanisms in the same change when a catalog replaces them.
- Update `docs/architecture.md`, `catalogs/`, and `GLOSSARY.md` in the same change whenever introducing a new domain term or workspace file.
- Use positive framing in instructions, prompts, catalogs, and outputs; negative constraints live in **Deterministic gates**.
- Run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of finishing local work, and report verified local checks separately from pending remote CI checks.

## Skills Contract (`catalogs/skills.json`)

`catalogs/skills.json` is the single source of truth for all active and planned **Skills** (superseded `skills/core/*.md` files have been retired):

- Narrow **Core skills** (`is_core: true`, universal across every microstep): `compact-handoff`, `one-primary-output`, `positive-framing`, and `scope-to-projected-slice`.
- Scoped governance and review **Skills** (`is_core: false`, activated selectively by `steps` and `applies_to_harnesses` so lean microsteps stay focused): `glossary-compliance`, `source-of-truth-alignment`, `surface-disagreement`, and `init-microstep` (file-backed under `skills/init-microstep.md`).
