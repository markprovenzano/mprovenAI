# Handoff

## Current repository state
- Latest `main` commit: `1f88f99` (`Implement Step 4: Refactor execution to be data-driven (#54)`)
- Latest verified merge: PR #54 merged (`milestone4-step4-execution`, Issue #38)
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, starter catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Completed Milestone 1 slice (`milestone1-crash-recovery-replay`, merged in PR #25): explicit UTF-8 reads across `harness/run_gates.py`, `harness/harness.py`, and `harness/reflect_readme.py`; atomic Ledger commit and `INIT -> INIT_COMPLETE -> COMPLETE` progression in `harness/handlers/init.py`; crash-recovery replay test suite in `tests/test_replay.py`.
- Completed workspace cleanup (`cleanup-workspace-and-agents-md`, merged in PR #26): `.gitignore`, root `AGENTS.md` referencing `skills/core/*.md` in place, removal of superseded legacy `glossary-skill.md`, and JSON catalog alignment in `PLAN.md` and `GLOSSARY.md`.
- Completed Milestone 2 Slice 1 (`milestone2-projection-schema-validate`, merged in PR #27): pure Ledger-to-context projection in `projection/project.py` (`projection/__init__.py`), JSON Schema `draft/2020-12` in `catalogs/schemas/step_decision.json`, deterministic validation in `harness/validate.py` wired into `harness/harness.py`, and unit tests in `tests/test_projection_and_validation.py`.
- Completed Milestone 2 Slice 2 (`milestone2-docs-and-adr`, merged in PR #28): `docs/architecture.md` and initial candidate ADR `docs/adr/0001-deterministic-six-step-harness.md` (marked Proposed awaiting ADR human gate approval).
- Completed Milestone 3 Slice 3A (`milestone3-first-skill-and-gate-seed`, merged in PR #29): first versioned step skill `skills/init-microstep.md`, deterministic skill loader/validator `harness/skills.py`, explicit skill projection wired into `harness/harness.py`, tightened pre/post-call runtime gates (`stateful_drift_detector`, payload history keys, `validate_ledger_state`, blank artifact checks), full non-short-circuiting gate sweep in `harness/run_gates.py`, `gate_ratchet_check` seed, and unit tests in `tests/test_skill_and_gate_seed.py`.
- Completed Milestone 3 Slice 3B (`milestone3-single-model-loop-slice`, merged in PR #30): wired an injectable `StepHandler` callable into `harness/harness.py` (defaulting to `init_handler`) while keeping pre/post-call deterministic gates unchanged, with unit tests in `tests/test_pluggable_handler.py`.
- Completed Milestone 3 Slice 3C (`milestone3-closeout-and-ratchet`): exposed gate-ratchet helpers on `harness/gates.py` and step-decision helpers on `harness/validate.py`, with unit tests in `tests/test_milestone3_closeout.py`.
- Completed Milestone 4 Step 1 (Issue #37, merged via PR #51): centralized core JSON schemas under `catalogs/schemas/` (`roles.json`, `principles.json`, `input_formats.json`, `output_formats.json`, `failures.json`, `skills.json`, `step_decision.json`, `compact_ledger_delta.json`, `state_of_union_card.json`) with strict Draft 2020-12 array-wrapped validation.
- Completed Milestone 4 Step 2 (Issue #35, merged via PR #52): added strict Draft 2020-12 schemas `catalogs/schemas/tools.json`, `catalogs/schemas/gates.json`, `catalogs/schemas/memory.json`, and `catalogs/schemas/telemetry.json`; migrated starter tools and gates into `catalogs/tools.json` and `catalogs/gates.json`.
- Completed Milestone 4 Step 3 (Issue #34, merged via PR #53): added strict Draft 2020-12 schemas `catalogs/schemas/models.json`, `catalogs/schemas/harnesses.json`, `catalogs/schemas/routers.json`, and `catalogs/schemas/resilience.json`; migrated starter routing, execution, and resilience catalogs into JSON.
- Completed Milestone 4 Step 4 (Issue #38, merged via PR #54): refactored `harness/run_gates.py` and `harness/skills.py` to execute defensively from `catalogs/gates.json`, `catalogs/failures.json`, `catalogs/skills.json`, and `catalogs/output_formats.json`; dismantled legacy `catalogs/choice.json` and `catalogs/failure.json`; added defensive tests in `tests/test_data_driven_execution.py`.
- Active Milestone 4 Step 5 branch (`milestone4-step5-dynamic-ci`, Issue #39): refactored `.github/workflows/gates.yml` into a thin CI runner executing `python -m harness.run_gates` and `python -m unittest discover -s tests -v`; added active `ci_workflow_guardrail_check` plus planned `gitleaks`, `codecov`, and `codecov_coverage_upload` catalog entries in `catalogs/tools.json` and `catalogs/gates.json`; lifted the fixed 6-step loop restriction and refactored `harness/harness.py` to build dynamic execution sequences (`execution_stages`) and bounded loops (`run_loop`) defensively from `catalogs/harnesses.json` across divergent `dev`, `prod`, and `ci_review` profiles; trimmed migrated design prose from `PLAN.md` and updated `docs/architecture.md`, `GLOSSARY.md`, and `AGENTS.md`; added defensive unit tests in `tests/test_dynamic_loop_and_ci.py`.
- **Active Milestone 4 Epic (Issue #33):** The transition to a Data-Driven Catalog system is tracked in 6 chronological steps (Steps 1-4 complete via PRs #51-#54; Step 5 active on `milestone4-step5-dynamic-ci` for Issue #39; next is Step 6 `PLAN.md` retirement).

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified on disk: `PYTHONUTF8=1 python -m harness.run_gates` passes (exit code 0); `PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (exit code 0).
- Pending: PR creation/merge for `milestone4-step5-dynamic-ci` (Issue #39), ADR 0001 human gate approval, and remote GitHub Actions CI (`gates-and-tests` running `python -m harness.run_gates` and `python -m unittest discover -s tests -v`).

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `PLAN.md`, `GLOSSARY.md`, and `HANDOFF.md` first. Run `PYTHONUTF8=1 python -m harness.run_gates`, `python -m unittest discover -s tests -v`, and `pre-commit run --all-files` before opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Dynamic catalog-driven harness loop loaded from catalogs/harnesses.json. Zero new architecture layers. Models appear only as selectable catalog entries with zero active entries in catalogs/models.json until live adapter activation.
Milestone 4 (Data-Driven Catalogs, Epic Issue #33) is active: Steps 1-4 merged via PRs #51-#54; Step 5 (Issue #39) on branch `milestone4-step5-dynamic-ci` turns `.github/workflows/gates.yml` into a thin CI runner, adds CI guardrails and planned CI tools (`gitleaks`, `codecov`) to `catalogs/tools.json` and `catalogs/gates.json`, refactors `harness/harness.py` for dynamic `dev`/`prod`/`ci_review` execution sequences and bounded loops from `catalogs/harnesses.json`, trims migrated prose from `PLAN.md`, updates `docs/architecture.md`, and adds unit tests in `tests/test_dynamic_loop_and_ci.py`. Next chronological step is Step 6.
Run PYTHONUTF8=1 python -m harness.run_gates, python -m unittest discover -s tests -v, and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest commit on disk.
```
