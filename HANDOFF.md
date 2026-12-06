# Handoff

## Current repository state
- Latest merged `main` commit: `10cf263` (`Implement Milestone 5 Slice 5.1: .venv tooling, RL trajectory schema, and boundary/secret guardrails (#57)`)
- Active Milestone 5 Slice 5.3 branch: `feat/milestone5-slice-5-3-harness-roadblock-loop`
- Completed Milestone 0-4 foundations (PRs #51-#56), Milestone 5 Slice 5.1 (PR #57), and Milestone 5 Slice 5.2 (`catalogs/roadmap.json`, `schema_maturity`, provisional Draft 2020-12 schemas, catalog refinements, and active non-blocking `dev_preflight_check`).
- Implemented Milestone 5 Slice 5.3 on `feat/milestone5-slice-5-3-harness-roadblock-loop`:
  1. Added `src/mprovenAI/harness/runtime_policy.py` and wired dynamic active `pre_call` and `post_call` gate evaluation from `catalogs/gates.json` (respecting `applies_to_harnesses` and `gate_type`) plus Failure catalog safeguards from `catalogs/failures.json` into `src/mprovenAI/harness/harness.py` while keeping locked core invariants intact.
  2. Implemented redacted **Roadblock record** capture (`catalogs/schemas/roadblock_record.json`) with optional `roadblock_callback` and deduplicated, bounded compact summaries in `ledger["roadblocks"]` when gates block, adversarial review disagrees, human approval declines, or resilience circuit breakers trip, while preserving the disk **Ledger** intact on blocked steps.
  3. Replaced hardcoded approval branches with declarative catalog-driven **Approval policy** evaluation (`mode`, `trigger_conditions`, `require_human_approval`, `complexity`).
  4. Hardened adaptive loop controls: fail-closed defaults when `adaptive_loop_policy` is omitted, strict `allow_iteration_scaling` enforcement, durable `attempt_counts` updates, `delta["next_step"]` transitions in `run_loop`, and bounded `catalogs/resilience.json` retries with circuit-breaker escalation.
  5. Enabled **RL trajectory record** emission across passing (`committed`, `reviewed`) and `blocked` outcomes using catalog gate, failure, and resilience penalty weights in `compute_step_reward`.
  6. Removed empty-model and zero-active enforcement from tests and source-of-truth docs so `catalogs/models.json` validates strictly against `catalogs/schemas/models.json` across both `"planned"` and `"active"` selectable entries while keeping model and routing selection declarative outside Python.
  7. Updated `catalogs/roadmap.json` (Slice 5.2 `completed`, Slice 5.3 `in_progress`), `catalogs/gates.json`, `AGENTS.md`, `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `tests/test_roadmap_catalog.py`, and `tests/test_milestone5_slice_5_3.py`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then prepend `$env:PATH = "$PWD\.venv\Scripts;$env:PATH"` with `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates` passes (exit code 0, all 34 active gates including `PASS dev_preflight_check`); `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (exit code 0); `PYTHONPATH=src PYTHONUTF8=1 coverage run -m unittest discover -s tests -v && coverage report -m --fail-under=80` passes (exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0).
- Pending remote checks: remote GitHub Actions CI (`gates-and-tests`) on pushed branch `feat/milestone5-slice-5-3-harness-roadblock-loop`, Slice 5.3 PR review/merge into `main`, and human approval for candidate ADRs 0001 and 0002 under the **ADR human gate**.

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `PLAN.md`, and `catalogs/roadmap.json` first. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, PLAN.md, and catalogs/roadmap.json first.
Core code lives in src/mprovenAI/ with catalog-driven adaptive harness loops loaded from catalogs/harnesses.json, runtime catalog gate/approval/resilience/roadblock evaluation in src/mprovenAI/harness/runtime_policy.py, and strict Draft 2020-12 JSON schemas under catalogs/schemas/. Zero new architecture layers. Models appear strictly as selectable, schema-validated entries in catalogs/models.json.
Milestone 5 Slice 5.1 (PR #57) is merged on main (`10cf263`), Slice 5.2 is completed, and Slice 5.3 is implemented on `feat/milestone5-slice-5-3-harness-roadblock-loop`: dynamic pre_call/post_call catalog gates and Failure catalog safeguards, redacted roadblock_record capture with deduplicated bounded ledger["roadblocks"], declarative catalog-driven approval_policy, fail-closed adaptive_loop_policy and allow_iteration_scaling enforcement, durable attempt_counts and next_step transitions, bounded resilience retries/circuit breaking, and catalog-weighted RL trajectory emission across passing and blocked outcomes. Next slice in catalogs/roadmap.json is Slice 5.4 (pure projection config passing and catalog-driven routing with shadow evaluation).
Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
