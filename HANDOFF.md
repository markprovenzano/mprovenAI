# Handoff

## Current repository state
- Latest `main` commit: `fb8bd3e375dd0d05b7ba4b208b34d831a1ce06fb` (`Merge pull request #27 from markprovenzano/milestone2-projection-schema-validate`)
- Latest verified merge: PR #27 merged (`milestone2-projection-schema-validate`)
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Completed Milestone 1 slice (`milestone1-crash-recovery-replay`, merged in PR #25): explicit UTF-8 reads across `harness/run_gates.py`, `harness/harness.py`, and `harness/reflect_readme.py`; atomic Ledger commit and `INIT -> INIT_COMPLETE -> COMPLETE` progression in `harness/handlers/init.py`; crash-recovery replay test suite in `tests/test_replay.py`.
- Completed workspace cleanup (`cleanup-workspace-and-agents-md`, merged in PR #26): `.gitignore`, root `AGENTS.md` referencing `skills/core/*.md` in place, removal of superseded legacy `glossary-skill.md`, and JSON catalog alignment in `PLAN.md` and `GLOSSARY.md`.
- Completed Milestone 2 Slice 1 (`milestone2-projection-schema-validate`, merged in PR #27): pure Ledger-to-context projection in `projection/project.py` (`projection/__init__.py`), JSON Schema `draft/2020-12` in `schemas/step_decision.json`, deterministic validation in `harness/validate.py` wired into step 5 of `harness/harness.py`, and unit tests in `tests/test_projection_and_validation.py`.
- Active Milestone 2 Slice 2 branch (`milestone2-docs-and-adr`): drafts `docs/architecture.md` and initial candidate ADR `docs/adr/0001-deterministic-six-step-harness.md` (marked Proposed awaiting ADR human gate approval), and updates `PLAN.md` and `HANDOFF.md`.
- Next planned milestone: Milestone 3 (First Skill + Single-Model Loop + Gate Ratchet Seed) after Milestone 2 Slice 2 review and ADR human gate decision.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified on disk: `PYTHONUTF8=1 python -m harness.run_gates` passes (exit code 0); `python -m unittest discover -s tests -v` passes (15/15 tests, exit code 0); `docs/architecture.md`, `docs/adr/0001-deterministic-six-step-harness.md`, and `HANDOFF.md` pass framing, drift, domain-term, and `handoff_check` checks.
- Pending: human review of `docs/architecture.md` and candidate ADR 0001 (`ADR human gate`), branch push, PR creation/merge, and remote GitHub Actions CI (`negative-framing`, `readme-reflection`, and `pre-commit` with `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`) for `milestone2-docs-and-adr`.

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `PLAN.md`, `GLOSSARY.md`, and `HANDOFF.md` first. Run `PYTHONUTF8=1 python -m harness.run_gates`, `python -m unittest discover -s tests -v`, and `pre-commit run --all-files` before opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries.
Milestone 0, Milestone 1, workspace cleanup, and Milestone 2 Slice 1 are complete on main (fb8bd3e). Milestone 2 Slice 2 adds docs/architecture.md and candidate ADR 0001 awaiting ADR human gate approval; next milestone is Milestone 3.
Run PYTHONUTF8=1 python -m harness.run_gates, python -m unittest discover -s tests -v, and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest commit on disk.
```
