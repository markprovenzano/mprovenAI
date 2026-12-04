# Handoff

## Current repository state
- Latest `main` commit: `6f02171799c15cb2fada30ef2ff583679d2edb1e` (`Merge pull request #31 from markprovenzano/milestone3-closeout-and-ratchet`)
- Latest verified merge: PR #31 merged (`milestone3-closeout-and-ratchet`)
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Completed Milestone 1 slice (`milestone1-crash-recovery-replay`, merged in PR #25): explicit UTF-8 reads across `harness/run_gates.py`, `harness/harness.py`, and `harness/reflect_readme.py`; atomic Ledger commit and `INIT -> INIT_COMPLETE -> COMPLETE` progression in `harness/handlers/init.py`; crash-recovery replay test suite in `tests/test_replay.py`.
- Completed workspace cleanup (`cleanup-workspace-and-agents-md`, merged in PR #26): `.gitignore`, root `AGENTS.md` referencing `skills/core/*.md` in place, removal of superseded legacy `glossary-skill.md`, and JSON catalog alignment in `PLAN.md` and `GLOSSARY.md`.
- Completed Milestone 2 Slices 1 and 2 (`milestone2-projection-schema-validate` PR #27, `milestone2-docs-and-adr` PR #28): pure Ledger-to-context projection in `projection/project.py`, JSON Schema `draft/2020-12` in `schemas/step_decision.json`, deterministic validation in `harness/validate.py`, `docs/architecture.md`, and initial candidate ADR `docs/adr/0001-deterministic-six-step-harness.md`.
- Completed Milestone 3 Slices 3A, 3B, and 3C (PRs #29, #30, #31): first versioned step skill `skills/init-microstep.md`, deterministic skill loader/validator `harness/skills.py`, explicit skill projection wired into `harness/harness.py`, tightened runtime gates, gate-ratchet helpers, step-decision helpers, and pluggable `StepHandler` seam, while keeping `catalogs/choice.json` `"models": []` unchanged.
- Active Milestone 4 branch (`milestone4-plan-roadmap`): retires the chronological `PLAN.md` log into a catalog-backed active roadmap, establishing Milestones 4, 5, and 6; syncs `HANDOFF.md`.
- Next planned milestone: Milestone 5 (Intentional Skill/Tool Selector + Catalog-Driven Model Routing).

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified on disk: `PYTHONUTF8=1 python -m harness.run_gates` passes (exit code 0); `PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (42/42 tests, exit code 0); `PYTHONUTF8=1 pre-commit run --all-files` passes (exit code 0).
- Pending: local review of `milestone4-plan-roadmap`, branch push, PR creation/merge, ADR 0001 human gate approval, and remote GitHub Actions CI (`negative-framing`, `readme-reflection`, and `pre-commit` with `ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`) for `milestone4-plan-roadmap`.

## Transition note
A fresh session in Antigravity (which loads root `AGENTS.md` and `skills/core/*.md` automatically) or any catalog-selected model environment continues from the latest commit on disk. Read `PLAN.md`, `GLOSSARY.md`, and `HANDOFF.md` first. Run `PYTHONUTF8=1 python -m harness.run_gates`, `python -m unittest discover -s tests -v`, and `pre-commit run --all-files` before opening a PR.

## Fresh-session starter
Start a new conversation with this block:
```text
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries.
Milestones 0–3 are complete on main (6f02171). Milestone 4 (`milestone4-plan-roadmap`) retires the chronological `PLAN.md` history into a clean catalog-backed roadmap pointing to `docs/architecture.md`.
Run PYTHONUTF8=1 python -m harness.run_gates, python -m unittest discover -s tests -v, and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest commit on disk.
```