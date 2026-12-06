# Handoff

## Current repository state
- Latest merged `main` commit: `10cf263` (`Implement Milestone 5 Slice 5.1: .venv tooling, RL trajectory schema, and boundary/secret guardrails (#57)`)
- Active Milestone 5 Slice 5.2 branch: `feat/milestone5-slice-5-2-schemas-and-plan`
- Completed Milestone 0-4 foundations (PRs #51-#56) and Milestone 5 Slice 5.1 (PR #57): `src/mprovenAI/` layout, project-local `.venv` tooling (`pre-commit`, `ruff`, `mypy`, `vulture`, `deptry`, `coverage`), dedicated `catalogs/schemas/rl_trajectory_record.json`, aligned `compact_ledger_delta.json` `minLength: 1` bounds, relative-import and I/O/network stdlib boundary enforcement in `module_boundary_check`, expanded LLM API key secret scanning, and zero `"active"` entries in `catalogs/models.json`.
- Recorded full modular Milestone 5 plan in `catalogs/roadmap.json` (**Roadmap catalog**, validated by `catalogs/schemas/roadmap.json` and registered in `catalog_integrity_check`) covering Slices 5.1–5.6:
  - Slice 5.1 (`completed`, PR #57): environment/pre-commit setup and boundary/schema/secret guardrails.
  - Slice 5.2 (`in_progress`, `feat/milestone5-slice-5-2-schemas-and-plan`): provisional RL, goal, usage/quota, and roadblock/ratchet schemas, catalog refinements, cross-catalog integrity checks, and deterministic `dev_preflight_check` (planned entry registered in `catalogs/gates.json`), keeping zero `"active"` entries in `catalogs/models.json`.
  - Slice 5.3 (`planned`): harness loop hardening and automated roadblock-to-gate loop (dynamic pre/post-call catalog gates, always-on trajectory and roadblock capture, catalog-weighted rewards, resilience retries/circuit breaking, and explicit `dev` vs. `prod` approval boundaries).
  - Slice 5.4 (`planned`): pure context projection config passing (`input_formats.json`) and catalog-driven routing/quota/priority selection with `shadow_eval`.
  - Slice 5.5 (`planned`, ADR-gated): isolated `adapters/` boundary and secret-store contract keeping core modules free of direct adapter imports.
  - Slice 5.6 (`planned`): first live model adapter activation starting with local Ollama/Qwen on RTX 5090 (`local_gpu_default`) ahead of routed LiteLLM options (`coordination_routed_default`), backed by telemetry, budget/latency bounds, and gate ratcheting.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then prepend `$env:PATH = "$PWD\.venv\Scripts;$env:PATH"` with `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates` passes (exit code 0, all 33 active gates); `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (exit code 0); `PYTHONPATH=src PYTHONUTF8=1 coverage run -m unittest discover -s tests -v && coverage report -m --fail-under=80` passes (89% total coverage, exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0).
- Pending remote checks: Slice 5.2 schema and `dev_preflight_check` implementation and PR creation for `feat/milestone5-slice-5-2-schemas-and-plan`, human approval for candidate ADRs 0001 and 0002 under the **ADR human gate**, and remote GitHub Actions CI (`gates-and-tests`) once pushed.

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `PLAN.md`, and `catalogs/roadmap.json` first. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, PLAN.md, and catalogs/roadmap.json first.
Core code lives in src/mprovenAI/ with catalog-driven adaptive harness loops loaded from catalogs/harnesses.json and strict Draft 2020-12 JSON schemas under catalogs/schemas/. Zero new architecture layers. Models appear only as selectable catalog entries with zero active entries in catalogs/models.json until Slice 5.6 live adapter activation.
Milestone 5 Slice 5.1 (PR #57) is merged on main (`10cf263`). Branch `feat/milestone5-slice-5-2-schemas-and-plan` holds the modular Milestone 5 Roadmap catalog (`catalogs/roadmap.json`, Slices 5.1-5.6) and planned `dev_preflight_check` entry ready for Slice 5.2 provisional schema and preflight implementation.
Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
