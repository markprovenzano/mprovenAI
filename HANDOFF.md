# Handoff

## Current repository state
- Latest `main` commit: `5c06db8` (`Merge pull request #53 from markprovenzano/milestone4-step3-routing`)
- Latest verified merge: PR #53 merged (`milestone4-step3-routing`, Issue #34)
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, starter catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Completed Milestone 1 slice (`milestone1-crash-recovery-replay`, merged in PR #25): explicit UTF-8 reads across `harness/run_gates.py`, `harness/harness.py`, and `harness/reflect_readme.py`; atomic Ledger commit and `INIT -> INIT_COMPLETE -> COMPLETE` progression in `harness/handlers/init.py`; crash-recovery replay test suite in `tests/test_replay.py`.
- Completed workspace cleanup (`cleanup-workspace-and-agents-md`, merged in PR #26): `.gitignore`, root `AGENTS.md` referencing `skills/core/*.md` in place, removal of superseded legacy `glossary-skill.md`, and JSON catalog alignment in `PLAN.md` and `GLOSSARY.md`.
- Completed Milestone 2 Slice 1 (`milestone2-projection-schema-validate`, merged in PR #27): pure Ledger-to-context projection in `projection/project.py` (`projection/__init__.py`), JSON Schema `draft/2020-12` in `catalogs/schemas/step_decision.json`, deterministic validation in `harness/validate.py` wired into step 5 of `harness/harness.py`, and unit tests in `tests/test_projection_and_validation.py`.
- Completed Milestone 2 Slice 2 (`milestone2-docs-and-adr`, merged in PR #28): `docs/architecture.md` and initial candidate ADR `docs/adr/0001-deterministic-six-step-harness.md` (marked Proposed awaiting ADR human gate approval).
- Completed Milestone 3 Slice 3A (`milestone3-first-skill-and-gate-seed`, merged in PR #29): first versioned step skill `skills/init-microstep.md`, deterministic skill loader/validator `harness/skills.py`, explicit skill projection wired into step 2 of `harness/harness.py`, tightened step 3/5 runtime gates (`stateful_drift_detector`, payload history keys, `validate_ledger_state`, blank artifact checks), full non-short-circuiting gate sweep in `harness/run_gates.py`, `gate_ratchet_check` seed, and unit tests in `tests/test_skill_and_gate_seed.py`.
- Completed Milestone 3 Slice 3B (`milestone3-single-model-loop-slice`, merged in PR #30): wired an injectable `StepHandler` callable into step 4 of `harness/harness.py` (defaulting to `init_handler`) while keeping step 3/5 deterministic gates unchanged, with unit tests in `tests/test_pluggable_handler.py`.
- Completed Milestone 3 Slice 3C (`milestone3-closeout-and-ratchet`): exposed gate-ratchet helpers on `harness/gates.py` and step-decision helpers on `harness/validate.py`, with unit tests in `tests/test_milestone3_closeout.py`.
- Completed Milestone 4 Step 1 (Issue #37, merged via PR #51): centralized core JSON schemas under `catalogs/schemas/` (`roles.json`, `principles.json`, `input_formats.json`, `output_formats.json`, `failures.json`, `skills.json`, `step_decision.json`, `compact_ledger_delta.json`, `state_of_union_card.json`) with strict Draft 2020-12 array-wrapped validation.
- Completed Milestone 4 Step 2 (Issue #35, merged via PR #52): added strict Draft 2020-12 schemas `catalogs/schemas/tools.json`, `catalogs/schemas/gates.json`, `catalogs/schemas/memory.json`, and `catalogs/schemas/telemetry.json`; migrated starter tools and gates into `catalogs/tools.json` and `catalogs/gates.json`.
- Completed Milestone 4 Step 3 (Issue #34, merged via PR #53): added strict Draft 2020-12 schemas `catalogs/schemas/models.json`, `catalogs/schemas/harnesses.json`, `catalogs/schemas/routers.json`, and `catalogs/schemas/resilience.json`; migrated starter routing, execution, and resilience catalogs into JSON.
- Active Milestone 4 Step 4 branch (`milestone4-step4-execution`, Issue #38): refactored `harness/run_gates.py` to load and evaluate gates and failure rules defensively from `catalogs/gates.json` and `catalogs/failures.json`; refactored `harness/skills.py` to resolve core and step skills dynamically from `catalogs/skills.json`; populated `catalogs/output_formats.json`, `catalogs/skills.json`, and `catalogs/failures.json`; dismantled legacy `catalogs/choice.json` and `catalogs/failure.json` and repointed code, tests, and docs to granular catalogs; added defensive unit tests in `tests/test_data_driven_execution.py` while keeping the single 6-step loop in `harness/harness.py`, crash-recovery safety, and zero active entries in `catalogs/models.json` intact.
- **Active Milestone 4 Epic (Issue #33):** The transition to a Data-Driven Catalog system is tracked in 6 chronological steps (Step 1 complete via PR #51; Step 2 complete via PR #52; Step 3 complete via PR #53; Step 4 active on `milestone4-step4-execution` for Issue #38; next is Step 5). `PLAN.md` is actively trimmed as each catalog migrates into JSON ahead of Step 6 retirement.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified on disk: `PYTHONUTF8=1 python -m harness.run_gates` passes (exit code 0); `PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (exit code 0).
- Pending: PR creation/merge for `milestone4-step4-execution` (Issue #38), ADR 0001 human gate approval, and remote GitHub Actions CI (`negative-framing`, `readme-reflection`, and `pre-commit` with `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`).

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `PLAN.md`, `GLOSSARY.md`, and `HANDOFF.md` first. Run `PYTHONUTF8=1 python -m harness.run_gates`, `python -m unittest discover -s tests -v`, and `pre-commit run --all-files` before opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries with zero active entries in catalogs/models.json until live adapter activation.
Milestone 4 (Data-Driven Catalogs, Epic Issue #33) is active: Steps 1-3 merged via PRs #51, #52, #53; Step 4 (Issue #38) on branch `milestone4-step4-execution` refactors `harness/run_gates.py` and `harness/skills.py` to be defensively catalog-driven via `catalogs/gates.json`, `catalogs/failures.json`, `catalogs/skills.json`, and `catalogs/output_formats.json`, dismantles legacy `catalogs/choice.json` and `catalogs/failure.json`, trims migrated prose from `PLAN.md`, and adds defensive tests in `tests/test_data_driven_execution.py`. Next chronological step is Step 5.
Run PYTHONUTF8=1 python -m harness.run_gates, python -m unittest discover -s tests -v, and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest commit on disk.
```
