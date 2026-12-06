# Handoff

## Current repository state
- Latest merged `main` commit: `f6afdd1` (`Implement Step 6: Retire PLAN.md and Audit Architecture (#56)`)
- Active Milestone 5 Slice 5.1 branch: `feat/milestone5-slice-5-1-env-and-guardrails` (local `.venv` environment repair + pre-adapter schema hygiene and boundary guardrails)
- Completed Milestone 0-4 foundations (PRs #51-#56): `src/mprovenAI/` package layout, centralized Draft 2020-12 JSON schemas under `catalogs/schemas/`, catalog-driven adaptive **Harness** loops (`catalogs/harnesses.json`), pure **Context projection**, active security/coverage/boundary/ADR checks, retired pointer `PLAN.md`, and zero `"active"` entries in `catalogs/models.json`.
- Completed Milestone 5 Slice 5.1 on `feat/milestone5-slice-5-1-env-and-guardrails`:
  1. Added `.venv/` and `venv/` to `.gitignore` and configured a project-local `.venv` (`python -m venv .venv && .venv\Scripts\python.exe -m pip install -e . --group dev`) providing `pre-commit`, `ruff`, `mypy`, `vulture`, `deptry`, and `coverage`.
  2. Created dedicated `catalogs/schemas/rl_trajectory_record.json` and updated `rl_trajectory_record.schema_ref` in `catalogs/output_formats.json`; aligned `minLength: 1` bounds in `catalogs/schemas/compact_ledger_delta.json` with `catalogs/schemas/step_decision.json`.
  3. Hardened `module_boundary_check` in `src/mprovenAI/harness/code_checks.py` to resolve relative imports (`node.level > 0`) and isolate `src/mprovenAI/projection/` from I/O and network stdlib modules, and expanded `SECRET_PATTERNS` for common LLM provider API key prefixes.
  4. Updated `docs/architecture.md`, `GLOSSARY.md`, `catalogs/gates.json`, and unit tests covering all Slice 5.1 fixes while keeping all `catalogs/models.json` entries `"planned"`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then prepend `$env:PATH = "$PWD\.venv\Scripts;$env:PATH"` with `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates` passes (exit code 0, all 33 active gates); `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0).
- Pending remote checks: PR creation/merge for `feat/milestone5-slice-5-1-env-and-guardrails`, human approval for candidate ADRs 0001 and 0002 under the **ADR human gate**, and remote GitHub Actions CI (`gates-and-tests` running Gitleaks, `python -m mprovenAI.harness.run_gates`, `coverage` >= 80%, and Codecov upload).

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, and `PLAN.md` first. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, and PLAN.md first.
Core code lives in src/mprovenAI/ with catalog-driven adaptive harness loops loaded from catalogs/harnesses.json and strict Draft 2020-12 JSON schemas under catalogs/schemas/. Zero new architecture layers. Models appear only as selectable catalog entries with zero active entries in catalogs/models.json until live adapter activation.
Milestone 4 (PRs #51-#56) is merged on main (`f6afdd1`). Milestone 5 Slice 5.1 is in progress on `feat/milestone5-slice-5-1-env-and-guardrails`: local `.venv` setup, `catalogs/schemas/rl_trajectory_record.json` schema fix, `compact_ledger_delta.json` minLength alignment, relative-import and I/O/network stdlib boundary enforcement in `code_checks.py`, and expanded LLM API key secret scanning.
Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
