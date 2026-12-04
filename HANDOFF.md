# Handoff

## Current repository state
- Latest `main` commit: `e9b3c1e846aa55211dc159d6946378880ee43202` (`Merge pull request #25 from markprovenzano/milestone1-crash-recovery-replay`)
- Latest verified merge: PR #25 merged (`milestone1-crash-recovery-replay`)
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Completed Milestone 1 slice (`milestone1-crash-recovery-replay`, merged in PR #25): explicit UTF-8 reads across `harness/run_gates.py`, `harness/harness.py`, and `harness/reflect_readme.py`; atomic Ledger commit and `INIT -> INIT_COMPLETE -> COMPLETE` progression in `harness/handlers/init.py`; crash-recovery replay test suite in `tests/test_replay.py`.
- Active local cleanup branch (`cleanup-workspace-and-agents-md`): adds `.gitignore` for `__pycache__/` and runtime `ledger/current.json` artifacts, adds root `AGENTS.md` referencing `skills/core/*.md` in place, removes superseded legacy `glossary-skill.md`, aligns `PLAN.md` and `GLOSSARY.md` (workspace files, duplicate `m0-sot-skill` cleanup, JSON catalog wording), and refreshes `HANDOFF.md`.
- Next planned milestone: Milestone 2 (`projection/project.py`, `schemas/step_decision.json`, `harness/validate.py`, `docs/architecture.md`, `docs/adr/`).

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified on disk: `PYTHONUTF8=1 python -m harness.run_gates` passes (exit code 0); `python -m unittest discover -s tests -v` passes (6/6 tests, exit code 0); `handoff_check` on `HANDOFF.md` and framing/drift/domain checks on `AGENTS.md` and `HANDOFF.md` pass.
- Pending: remote GitHub Actions CI (`negative-framing`, `readme-reflection`, and `pre-commit` with `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`) and PR actions on branch `cleanup-workspace-and-agents-md`.

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `PLAN.md`, `GLOSSARY.md`, and `HANDOFF.md` first. Run `PYTHONUTF8=1 python -m harness.run_gates`, `python -m unittest discover -s tests -v`, and `pre-commit run --all-files` before opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries.
Milestone 0 foundations and Milestone 1 deterministic Ledger crash-recovery replay are complete on main (e9b3c1e). Next work begins at Milestone 2 or deferred harness wiring.
Run PYTHONUTF8=1 python -m harness.run_gates, python -m unittest discover -s tests -v, and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest commit on disk.
```
