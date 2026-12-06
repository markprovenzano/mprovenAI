# Handoff

## Current repository state
- Latest merged `main` commit: `be5c806` (`Implement Milestone 5 Slice 5.3: harness loop hardening, roadblock loop, and remove empty-model enforcement (#59)`)
- Active Milestone 5 Slice 5.4 branch: `feat/milestone5-slice-5-4-catalog-routing-and-projection`
- Completed Milestone 0-4 foundations (PRs #51-#56), Milestone 5 Slice 5.1 (PR #57), Milestone 5 Slice 5.2 (PR #58), and Milestone 5 Slice 5.3 (PR #59).
- Implemented Milestone 5 Slice 5.4 on `feat/milestone5-slice-5-4-catalog-routing-and-projection`:
  1. Updated `catalogs/roadmap.json` as the single roadmap source of truth: recorded PR `#58` on Slice 5.2, marked Slice 5.3 `completed` with PR `#59` (`be5c806`), and marked Slice 5.4 `in_progress` on `feat/milestone5-slice-5-4-catalog-routing-and-projection`.
  2. Exposed selectable trade-off options in strict Draft 2020-12 catalogs rather than hardcoding choices in Python: selectable **Roadblock persistence policy** modes (`ledger_embedded`, `companion_jsonl`, `dual_ledger_and_jsonl`, `callback_only`) in `catalogs/harnesses.json` paired with `roadblock_jsonl_queue` in `catalogs/memory.json`, plus selectable **Projection profile** options (`compact_phase_slice`, `minimal_ledger_slice`, `expanded_retry_slice`, `audit_review_slice`) in `catalogs/input_formats.json` and override fields in `catalogs/schemas/goal_context.json` and `catalogs/schemas/rl_trajectory_record.json`.
  3. Extended pure **Context projection** (`src/mprovenAI/projection/project.py`) to accept caller-supplied `catalogs/input_formats.json` slice configuration (`input_format`), whitelisted `retry_context`, token/list budgets, deterministic truncation (`prioritize_errors`, `drop_oldest`, `tail_summary`, `section_budget`), markdown or compact rendering, and optional `redactor` callables while maintaining zero harness, skill, adapter, I/O, or network imports.
  4. Implemented catalog-driven routing and **Shadow evaluation** in `src/mprovenAI/harness/routing.py` evaluating `goal_context`, `usage_snapshot`, `catalogs/models.json`, and `catalogs/routers.json` across capabilities, `context_tier`, `privacy_tier`, `allowed_harness_types`, latency/cost bounds, per-slot health/cooldown/rate headroom, acyclic `fallback_chain` traversal, `quota_degradation_policy`, multi-objective `scoring_weights`, deterministic tie-breakers, and counterfactual propensity logging with zero hardcoded model or router identifiers.
  5. Wired selectable projection profiles, roadblock persistence modes, and routing/shadow telemetry cleanly through `src/mprovenAI/harness/runtime_policy.py` and `src/mprovenAI/harness/harness.py`, updated `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `catalogs/gates.json`, `tests/test_roadmap_catalog.py`, and added unit tests in `tests/test_milestone5_slice_5_4.py`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then prepend `$env:PATH = "$PWD\.venv\Scripts;$env:PATH"` with `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `PYTHONPATH=src PYTHONUTF8=1 .venv\Scripts\python.exe -m mprovenAI.harness.run_gates` passes (exit code 0, all 34 active gates including `PASS dev_preflight_check`); `PYTHONPATH=src PYTHONUTF8=1 .venv\Scripts\coverage.exe run -m unittest discover -s tests -v && .venv\Scripts\coverage.exe report -m --fail-under=80` passes (exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0).
- Pending remote checks: remote GitHub Actions CI (`gates-and-tests`) on pushed branch `feat/milestone5-slice-5-4-catalog-routing-and-projection`, Slice 5.4 PR review/merge into `main`, and human approval for candidate ADRs 0001 and 0002 (plus upcoming Slice 5.5 `adapters/` candidate ADR) under the **ADR human gate**.

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `PLAN.md`, and `catalogs/roadmap.json` first. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, PLAN.md, and catalogs/roadmap.json first.
Core code lives in src/mprovenAI/ with catalog-driven adaptive harness loops (`src/mprovenAI/harness/harness.py`), runtime gate/approval/resilience/roadblock-persistence evaluation (`src/mprovenAI/harness/runtime_policy.py`), catalog-driven routing with quota degradation and shadow evaluation (`src/mprovenAI/harness/routing.py`), pure projection accepting caller-supplied catalogs/input_formats.json config (`src/mprovenAI/projection/project.py`), and strict Draft 2020-12 JSON schemas under catalogs/schemas/. Zero new architecture layers. Models and routers appear strictly as selectable, schema-validated catalog entries.
Milestone 5 Slices 5.1 (PR #57), 5.2 (PR #58), and 5.3 (PR #59, `be5c806`) are merged on main. Slice 5.4 is implemented on `feat/milestone5-slice-5-4-catalog-routing-and-projection`: pure projection config passing from catalogs/input_formats.json (including retry context projection), selectable roadblock persistence modes (`ledger_embedded`, `companion_jsonl`, `dual_ledger_and_jsonl`, `callback_only`) and projection profiles, catalog-driven routing over goal_context, usage_snapshot, models.json, and routers.json, and shadow evaluation counterfactual logging in rl_trajectory_record. Next slice in catalogs/roadmap.json is Slice 5.5 (ADR-gated isolated `adapters/` package boundary and secret-store contract).
Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
