# Handoff

## Current repository state
- Latest `main` commit: `a4c0e105a9065571a9495ba268548830343204b2` (`Merge pull request #30 from markprovenzano/milestone3-single-model-loop-slice`)
- Latest verified merge: PR #30 merged (`milestone3-single-model-loop-slice`)
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Completed Milestone 1 slice (`milestone1-crash-recovery-replay`, merged in PR #25): explicit UTF-8 reads across `harness/run_gates.py`, `harness/harness.py`, and `harness/reflect_readme.py`; atomic Ledger commit and `INIT -> INIT_COMPLETE -> COMPLETE` progression in `harness/handlers/init.py`; crash-recovery replay test suite in `tests/test_replay.py`.
- Completed workspace cleanup (`cleanup-workspace-and-agents-md`, merged in PR #26): `.gitignore`, root `AGENTS.md` referencing `skills/core/*.md` in place, removal of superseded legacy `glossary-skill.md`, and JSON catalog alignment in `PLAN.md` and `GLOSSARY.md`.
- Completed Milestone 2 Slice 1 (`milestone2-projection-schema-validate`, merged in PR #27): pure Ledger-to-context projection in `projection/project.py` (`projection/__init__.py`), JSON Schema `draft/2020-12` in `schemas/step_decision.json`, deterministic validation in `harness/validate.py` wired into step 5 of `harness/harness.py`, and unit tests in `tests/test_projection_and_validation.py`.
- Completed Milestone 2 Slice 2 (`milestone2-docs-and-adr`, merged in PR #28): `docs/architecture.md` and initial candidate ADR `docs/adr/0001-deterministic-six-step-harness.md` (marked Proposed awaiting ADR human gate approval).
- Completed Milestone 3 Slice 3A (`milestone3-first-skill-and-gate-seed`, merged in PR #29): first versioned step skill `skills/init-microstep.md`, deterministic skill loader/validator `harness/skills.py`, explicit skill projection wired into step 2 of `harness/harness.py`, tightened step 3/5 runtime gates (`stateful_drift_detector`, payload history keys, `validate_ledger_state`, blank artifact checks), full non-short-circuiting gate sweep in `harness/run_gates.py`, `gate_ratchet_check` seed, and unit tests in `tests/test_skill_and_gate_seed.py`.
- Completed Milestone 3 Slice 3B (`milestone3-single-model-loop-slice`, merged in PR #30): wired an injectable `StepHandler` callable into step 4 of `harness/harness.py` (defaulting to `init_handler`) while keeping step 3/5 deterministic gates and `catalogs/choice.json` `"models": []` unchanged, with unit tests in `tests/test_pluggable_handler.py`.
- Active Milestone 3 Slice 3C branch (`milestone3-closeout-and-ratchet`, branched from `main` at `a4c0e105a9065571a9495ba268548830343204b2`): exposes clean gate-ratchet helpers (`build_gate_ratchet_record`, `evaluate_gate_ratchet`, plus rationale history checks) on `harness/gates.py` and step-decision helpers (`build_step_decision`, `check_step_decision_text_gates`, `evaluate_step_decision`) on `harness/validate.py`; wires them into `harness/handlers/init.py`, `harness/harness.py`, and `harness/run_gates.py`; adds unit tests in `tests/test_milestone3_closeout.py`; updates `PLAN.md`, `docs/architecture.md`, and `HANDOFF.md` while keeping the single 6-step loop, pure `projection/` layer, and `catalogs/choice.json` `"models": []` unchanged.
- Completed Milestone 4 Step 1 (Issue #37, merged via PR #51): centralized core JSON schemas under `catalogs/schemas/` (`roles.json`, `principles.json`, `input_formats.json`, `output_formats.json`, `failures.json`, `skills.json`, `step_decision.json`, `compact_ledger_delta.json`, `state_of_union_card.json`) with strict Draft 2020-12 array-wrapped validation.
- Active Milestone 4 Step 2 branch (`milestone4-step2-tools-gates`, Issue #35): defines strict Draft 2020-12 schemas `catalogs/schemas/tools.json`, `catalogs/schemas/gates.json`, `catalogs/schemas/memory.json`, and `catalogs/schemas/telemetry.json`; migrates legacy starter tools and gates into `catalogs/tools.json` and `catalogs/gates.json`; wires schema validation and category-based agnostic contract loading in `harness/validate.py` and `harness/run_gates.py`; strips migrated starter prose from `PLAN.md` and updates `GLOSSARY.md` and `docs/architecture.md` while preserving the single 6-step loop and `catalogs/choice.json` `"models": []`.
- **Active Milestone 4 Epic (Issue #33):** The transition to a Data-Driven Catalog system is tracked in 6 chronological steps (Step 1 complete via PR #51; Step 2 ready for PR review; next is Step 3, Issue #34). `PLAN.md` is actively trimmed as each catalog migrates into JSON ahead of Step 6 retirement.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified on disk: `PYTHONUTF8=1 python -m harness.run_gates` passes (exit code 0); `PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (45/45 tests, exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (exit code 0).
- Pending: PR creation/merge for `milestone4-step2-tools-gates` (Issue #35), ADR 0001 human gate approval, and remote GitHub Actions CI (`negative-framing`, `readme-reflection`, and `pre-commit` with `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`).

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `PLAN.md`, `GLOSSARY.md`, and `HANDOFF.md` first. Run `PYTHONUTF8=1 python -m harness.run_gates`, `python -m unittest discover -s tests -v`, and `pre-commit run --all-files` before opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries.
Milestone 0, Milestone 1, workspace cleanup, Milestone 2 (Slices 1 and 2), and Milestone 3 Slices 3A and 3B are complete on main (a4c0e10). Active Milestone 3 closeout branch (`milestone3-closeout-and-ratchet`) exposes gate-ratchet helpers on `harness/gates.py` and step-decision helpers on `harness/validate.py` with unit tests in `tests/test_milestone3_closeout.py` while keeping step 3/5 deterministic gates, pure `projection/`, and `catalogs/choice.json` `"models": []` unchanged.
Milestone 4 (Data-Driven Catalogs, Epic Issue #33) is active: Step 1 (Issue #37) merged via PR #51; Step 2 (Issue #35) on branch `milestone4-step2-tools-gates` adds `tools.json`, `gates.json`, `memory.json`, and `telemetry.json` schemas, migrates `catalogs/tools.json` and `catalogs/gates.json`, and trims migrated prose from `PLAN.md`. Next chronological step is Step 3 (Issue #34).
Run PYTHONUTF8=1 python -m harness.run_gates, python -m unittest discover -s tests -v, and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest commit on disk.
```