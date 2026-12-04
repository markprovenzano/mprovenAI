# Handoff

## Current repository state
- Latest branch: main (at c14013d Merge pull request #24 from markprovenzano/design-multi-source-pipeline)
- Latest verified merge: PR #24 merged (`design-multi-source-pipeline`)
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Remaining open Milestone 0 items: none (Milestone 0 foundations complete).
- Current Milestone 1 slice (`milestone1-crash-recovery-replay`): explicit UTF-8 reads across `harness/run_gates.py`, `harness/harness.py`, and `harness/reflect_readme.py`; atomic Ledger commit and `INIT -> INIT_COMPLETE -> COMPLETE` progression in `harness/handlers/init.py`; crash-recovery replay test suite in `tests/test_replay.py`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified on disk: `python -m harness.run_gates` (with both default UTF-8 and `-X utf8=0` cp1252 mode) passes; `python -m unittest discover -s tests -v` passes; `handoff_check` on `HANDOFF.md` passes.
- Pending: GitHub Actions (`negative-framing`, `readme-reflection`, and `pre-commit` with `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`) on the upcoming PR, as `ruff`, `mypy`, and `pre-commit` are unavailable locally in this environment.


## Transition note
A fresh session in Antigravity or a stopgap Open WebUI (cloud model or local Qwen) continues from the latest main commit on disk. Read PLAN.md, GLOSSARY.md, and HANDOFF.md first. Run python -m harness.run_gates and pre-commit run --all-files before opening a PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries.
Milestone 0 foundations are complete. Next work begins at Milestone 1 or deferred items.
Run python -m harness.run_gates and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest main commit on disk.
```
