# Handoff

## Current repository state
- Latest merged `main` commit: `10cf263` (`Implement Milestone 5 Slice 5.1: .venv tooling, RL trajectory schema, and boundary/secret guardrails (#57)`)
- Active Milestone 5 Slice 5.2 branch: `feat/milestone5-slice-5-2-schemas-and-plan`
- Completed Milestone 0-4 foundations (PRs #51-#56) and Milestone 5 Slice 5.1 (PR #57): `src/mprovenAI/` layout, project-local `.venv` tooling (`pre-commit`, `ruff`, `mypy`, `vulture`, `deptry`, `coverage`), dedicated `catalogs/schemas/rl_trajectory_record.json`, aligned `compact_ledger_delta.json`, relative-import and I/O/network stdlib boundary enforcement, expanded LLM API key scanning, and zero `"active"` entries in `catalogs/models.json`.
- Completed Milestone 5 Slice 5.2 on `feat/milestone5-slice-5-2-schemas-and-plan`:
  1. Recorded full modular Milestone 5 slice plan (`5.1`–`5.6`) in `catalogs/roadmap.json` (**Roadmap catalog**, validated by `catalogs/schemas/roadmap.json`).
  2. Added **Schema maturity** (`"stable"` | `"provisional"`) to `catalogs/meta.json` and `catalogs/schemas/meta.json`.
  3. Added strict Draft 2020-12 schemas (`additionalProperties: false`) for **Goal context** (`catalogs/schemas/goal_context.json`), **Usage snapshot** (`catalogs/schemas/usage_snapshot.json`), **Roadblock record** (`catalogs/schemas/roadblock_record.json`), and `catalogs/schemas/gate_ratchet_record.json`.
  4. Extended `models`, `routers`, `harnesses`, `gates`, `failures`, `resilience`, `skills`, `roles`, `secrets`, `ledger`, and `step_decision` schemas and matching catalog entries with RL signals, dynamic prioritization, usage/quota bounds, roadblock capture, and catalog-driven **Approval policy** (`approval_policy` supporting `none`, `on_mutation`, `on_high_stakes`, and `always` plus declarative `trigger_conditions`), keeping zero `"active"` entries in `catalogs/models.json`.
  5. Implemented active non-blocking **Dev preflight check** (`dev_preflight_check`, `"blocking": false`) verifying local `.venv`, `pre-commit`, `PYTHONUTF8=1`, and `PYTHONPATH=src` with clear guidance while keeping CI runs green.
  6. Updated `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, and unit tests (`tests/test_roadmap_catalog.py`, `tests/test_milestone5_slice_5_2.py`).

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then prepend `$env:PATH = "$PWD\.venv\Scripts;$env:PATH"` with `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates` passes (exit code 0, all 34 active gates including `PASS dev_preflight_check`); `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (exit code 0); `PYTHONPATH=src PYTHONUTF8=1 coverage run -m unittest discover -s tests -v && coverage report -m --fail-under=80` passes (exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0).
- Pending remote checks: remote GitHub Actions CI (`gates-and-tests`) on pushed branch `feat/milestone5-slice-5-2-schemas-and-plan`, Slice 5.2 PR review/merge into `main`, and human approval for candidate ADRs 0001 and 0002 under the **ADR human gate**.

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `PLAN.md`, and `catalogs/roadmap.json` first. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, PLAN.md, and catalogs/roadmap.json first.
Core code lives in src/mprovenAI/ with catalog-driven adaptive harness loops loaded from catalogs/harnesses.json and strict Draft 2020-12 JSON schemas under catalogs/schemas/. Zero new architecture layers. Models appear only as selectable catalog entries with zero active entries in catalogs/models.json until Slice 5.6 live adapter activation.
Milestone 5 Slice 5.1 (PR #57) is merged on main (`10cf263`). Slice 5.2 is implemented and pushed on `feat/milestone5-slice-5-2-schemas-and-plan`: Roadmap catalog (`catalogs/roadmap.json`), schema_maturity metadata, provisional schemas (`goal_context.json`, `usage_snapshot.json`, `roadblock_record.json`, `gate_ratchet_record.json`), extended RL/quota/roadblock/approval_policy schemas and catalogs, and non-blocking `dev_preflight_check`. Next slice in catalogs/roadmap.json is Slice 5.3 (harness loop hardening and automated roadblock-to-gate loop).
Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
