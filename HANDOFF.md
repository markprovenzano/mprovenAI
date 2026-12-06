# Handoff

## Current repository state
- Latest `main` commit ahead of Step 6: `bcf6a01` (`Merge pull request #55 from markprovenzano/milestone4-step5-dynamic-ci`)
- Active Milestone 4 Step 6 branch: `milestone4-step6-audit-and-retire` (Issue #36 — Retire `PLAN.md` & Deep Architectural Audit)
- Completed Milestone 0-3 foundations: deterministic disk Ledger replay, pure **Context projection**, JSON Schema validation, living **Core skills**, pluggable step handler seam, **Gate ratchet check** helpers, and candidate ADR 0001.
- Completed Milestone 4 Steps 1-5 (PRs #51-#55): centralized Draft 2020-12 JSON schemas under `catalogs/schemas/`, migrated granular JSON catalogs, refactored gate and skill execution to be data-driven, and converted the harness loop to dynamic catalog-driven profiles.
- Completed Milestone 4 Step 6 (`milestone4-step6-audit-and-retire`, Issue #36):
  1. Reorganized Python packages into standard `src/mprovenAI/` layout (`src/mprovenAI/harness/`, `src/mprovenAI/projection/`), centralized `ledger/schema.json` into `catalogs/schemas/ledger.json`, updated `pyproject.toml` with full `setuptools` and coverage configuration, and removed legacy root `harness/`, `projection/`, and `ledger/` directories.
  2. Expanded `src/mprovenAI/harness/harness.py` and `catalogs/harnesses.json` for goal-driven dynamic stage expansion/contraction (`adaptive_loop_policy`), optional `adversarial_review`, `gate_ratchet_review`, and `emit_telemetry` stages, locked deterministic safety invariants, and RL-ready trajectory reward records (`rl_tuning`).
  3. Audited and expanded all JSON schemas and catalogs with production columns (`adapter_type`, `context_tier`, `max_input_tokens`, `adaptive_loop_policy`, `rl_tuning`, `rl_policy`, `rl_penalty`, `required_workflow_markers`), populated missing `input_formats.json`, `memory.json`, `telemetry.json`, and `roles.json` catalogs, aligned `principles.json` with its schema, and added strict Draft 2020-12 schemas for `secrets.json`, `templates.json`, `file_relationships.json`, and `meta.json` (keeping zero `"active"` entries in `catalogs/models.json`).
  4. Activated deferred checks across `catalogs/tools.json`, `catalogs/gates.json`, `.github/workflows/gates.yml`, `.pre-commit-config.yaml`, and `src/mprovenAI/harness/code_checks.py` + `run_gates.py`: `gitleaks`, `coverage`, `codecov`, `secret_scan`, `lockfile_check`, `module_boundary_check`, `complexity_cap`, `static_security_scan`, `build_and_artifact_verification`, `adr_presence_check`, `unit_and_integration_test_suite`, `test_coverage_threshold`, and `codecov_coverage_upload`.
  5. Retired `PLAN.md` to a concise pointer referencing `docs/architecture.md`, `docs/adr/`, `GLOSSARY.md`, `catalogs/`, and GitHub Issues; updated `README.md`, `reflect_readme.py`, `AGENTS.md`, `GLOSSARY.md`, and drafted candidate `docs/adr/0002-src-layout-and-adaptive-catalog-harness.md` awaiting **ADR human gate** approval.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk: `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates` passes (exit code 0); `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (81 tests, exit code 0); `PYTHONPATH=src PYTHONUTF8=1 coverage run -m unittest discover -s tests -v && coverage report -m --fail-under=80` passes (89% total branch+line coverage, exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (exit code 0).
- Pending remote checks: PR creation/merge for `milestone4-step6-audit-and-retire` (Issue #36), human approval for candidate ADRs 0001 and 0002 under the **ADR human gate**, and remote GitHub Actions CI (`gates-and-tests` running Gitleaks, `python -m mprovenAI.harness.run_gates`, `coverage` >= 80%, and Codecov upload).

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, and `PLAN.md` first. Run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, and PLAN.md first.
Core code lives in src/mprovenAI/ with catalog-driven adaptive harness loops loaded from catalogs/harnesses.json and strict Draft 2020-12 JSON schemas under catalogs/schemas/. Zero new architecture layers. Models appear only as selectable catalog entries with zero active entries in catalogs/models.json until live adapter activation.
Milestone 4 (Data-Driven Catalogs, Epic Issue #33) Step 6 (Issue #36) is complete on branch `milestone4-step6-audit-and-retire`: src/mprovenAI/ layout refactor, expanded catalogs with RL/adaptive-loop/context-tier/adapter columns, activated security/coverage/boundary/ADR checks in local gates and CI, and PLAN.md retired to a pointer referencing docs/architecture.md, catalogs/, and GitHub Issues.
Run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
