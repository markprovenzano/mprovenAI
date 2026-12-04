# Handoff

## Current repository state
- Latest `main` commit: `93f2a8e9fc360cdd4fb586b798f981dfd99b2f47` (`Merge pull request #28 from markprovenzano/milestone2-docs-and-adr`)
- Latest verified merge: PR #28 merged (`milestone2-docs-and-adr`)
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Completed Milestone 1 slice (`milestone1-crash-recovery-replay`, merged in PR #25): explicit UTF-8 reads across `harness/run_gates.py`, `harness/harness.py`, and `harness/reflect_readme.py`; atomic Ledger commit and `INIT -> INIT_COMPLETE -> COMPLETE` progression in `harness/handlers/init.py`; crash-recovery replay test suite in `tests/test_replay.py`.
- Completed workspace cleanup (`cleanup-workspace-and-agents-md`, merged in PR #26): `.gitignore`, root `AGENTS.md` referencing `skills/core/*.md` in place, removal of superseded legacy `glossary-skill.md`, and JSON catalog alignment in `PLAN.md` and `GLOSSARY.md`.
- Completed Milestone 2 Slice 1 (`milestone2-projection-schema-validate`, merged in PR #27): pure Ledger-to-context projection in `projection/project.py` (`projection/__init__.py`), JSON Schema `draft/2020-12` in `schemas/step_decision.json`, deterministic validation in `harness/validate.py` wired into step 5 of `harness/harness.py`, and unit tests in `tests/test_projection_and_validation.py`.
- Completed Milestone 2 Slice 2 (`milestone2-docs-and-adr`, merged in PR #28): `docs/architecture.md` and initial candidate ADR `docs/adr/0001-deterministic-six-step-harness.md` (marked Proposed awaiting ADR human gate approval).
- Active Milestone 3 Slice 3A branch (`milestone3-first-skill-and-gate-seed`): adds first versioned step skill `skills/init-microstep.md` and deterministic skill loader/validator `harness/skills.py`; wires explicit skill projection into step 2 of `harness/harness.py`; tightens step 3/5 runtime gates (`stateful_drift_detector`, payload history keys, `validate_ledger_state`, blank artifact checks), shared gate runner (`harness/run_gates.py` full non-short-circuiting sweep, real `HANDOFF.md`/skill/catalog checks, `gate_ratchet_check` seed), and unit tests in `tests/test_skill_and_gate_seed.py`; updates `PLAN.md`, `GLOSSARY.md`, `docs/architecture.md`, and `HANDOFF.md` while keeping `catalogs/choice.json` `"models": []`.
- Next planned slice: Milestone 3 Slice 3B (single-model adapter slice after Slice 3A review and approval).

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified on disk: `PYTHONUTF8=1 python -m harness.run_gates` passes (exit code 0); `PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (30/30 tests, exit code 0).
- Pending: local review of `milestone3-first-skill-and-gate-seed`, branch push, PR creation/merge, ADR 0001 human gate approval, and remote GitHub Actions CI (`negative-framing`, `readme-reflection`, and `pre-commit` with `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`) for `milestone3-first-skill-and-gate-seed`.

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `PLAN.md`, `GLOSSARY.md`, and `HANDOFF.md` first. Run `PYTHONUTF8=1 python -m harness.run_gates`, `python -m unittest discover -s tests -v`, and `pre-commit run --all-files` before opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries.
Milestone 0, Milestone 1, workspace cleanup, and Milestone 2 (Slices 1 and 2) are complete on main (93f2a8e). Milestone 3 Slice 3A (`milestone3-first-skill-and-gate-seed`) wires the first step skill (`skills/init-microstep.md`) through projection/harness and tightens deterministic validation and gate-ratchet coverage while keeping catalogs/choice.json models empty.
Run PYTHONUTF8=1 python -m harness.run_gates, python -m unittest discover -s tests -v, and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest commit on disk.
```
