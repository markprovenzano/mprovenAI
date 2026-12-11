---
description: Workspace rules for mprovenAI — loads authoritative source-of-truth guidance for catalog-driven selection, RL readiness, roadmap governance, adapter isolation, and balanced skill scoping.
---

# mprovenAI Workspace Rules

Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `catalogs/roadmap.json`, `catalogs/loop_topologies.json`, `catalogs/harnesses.json`, `catalogs/gates.json`, `catalogs/secrets.json`, `catalogs/principles.json`, and `PLAN.md` (concise pointer to `catalogs/` and GitHub Issues) first on every new conversation as the authoritative source of truth on disk.

## Core Invariants

- **Catalog-driven selection & adaptive loops**: Drive **Harness** execution stages, **Approval policy**, **Projection profile** (`catalogs/input_formats.json`), resilience retries (`catalogs/resilience.json`), **Roadblock persistence policy**, model capability slots (`catalogs/models.json`), and routing rules (`catalogs/routers.json`) dynamically from strict Draft 2020-12 JSON catalogs. Keep zero hardcoded model names, router identifiers, or rigid loop assumptions in Python while preserving locked core deterministic safety invariants and zero new architecture layers.
- **Stateless-leaning execution & disk Ledger**: Keep **Agents** stateless across invocations; the **Ledger** on disk (`ledger/current.json`, shaped by `catalogs/schemas/ledger.json`) is the sole durable state committed atomically after post-call deterministic gates pass.
- **RL readiness & counterfactual telemetry**: Emit compact, redacted, schema-valid **RL trajectory record** (`catalogs/schemas/rl_trajectory_record.json`) and **Roadblock record** payloads (including **Shadow evaluation** propensity scores) so future offline bandits and constrained RL loops optimize strictly within catalog-declared safety bounds.
- **Layered purity & adapter isolation**: Keep core Python modules organized under `src/mprovenAI/` (`harness/` and pure `projection/` with zero harness, adapter, I/O, or network imports) and isolate all external transport, secret-store, and telemetry integrations under `adapters/` with edge-only `secret://` resolution behind redacting `SecretValue` wrappers, enforced by `module_boundary_check`.
- **Single source of truth & roadmap governance**: Track modular implementation slices and planned work in `catalogs/roadmap.json` alongside GitHub Issues, keep permanent architectural decisions in the owning domain catalogs (`catalogs/loop_topologies.json`, `catalogs/harnesses.json`, `catalogs/gates.json`, `catalogs/secrets.json`, and `catalogs/principles.json`), remove superseded legacy files in the same commit when a catalog replaces them, and update `docs/architecture.md`, `catalogs/`, and `GLOSSARY.md` in the same change whenever introducing a new domain term or workspace file.
- **Positive framing & deterministic gates**: Use affirmative, positive framing across instructions, prompts, catalogs, skills, and documentation; express negative constraints exclusively as zero-token **Deterministic gates**.
- **Local `.venv` verification**: Run `.venv` pre-commit (`pre-commit run --all-files`), deterministic gates (`PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`), and full unit tests with coverage (`coverage run -m unittest discover -s tests -v && coverage report -m --fail-under=80`) ahead of finishing local work, reporting verified local checks separately from pending remote CI checks.

## Balanced Skills Contract (`catalogs/skills.json`)

`catalogs/skills.json` is the sole single source of truth for all active and planned **Skills** (both `skills/core/` and the legacy `skills/` directory have been retired):

- **Lean universal Core skills** (`is_core: true`, applied across every microstep so small runs stay fast and unencumbered): `compact-handoff`, `one-primary-output`, `positive-framing`, and `scope-to-projected-slice`.
- **Selectively scoped step, governance, onboarding, verification, and review Skills** (`is_core: false`, activated dynamically by `steps` and `applies_to_harnesses` so tiny microsteps inherit only relevant contracts): active `init-microstep`, `glossary-compliance`, `source-of-truth-alignment`, `surface-disagreement`, `catalog-entry-onboarding`, `guided-secret-setup`, and `scoped-verification-checks` (carrying the declarative **Check selection policy**), plus planned `gate-ratchet-review`, `adversarial-challenge`, and `crawling-consistency-audit`.
