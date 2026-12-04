# Handoff

## Current repository state
- Latest branch: main (at b605cbb Merge pull request #23 from markprovenzano/design-disagreeable-crawl)
- Latest verified merge: PR #23 merged, design-disagreeable-crawl deleted
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design, multi-source pipeline design.
- Remaining open Milestone 0 items: none (Milestone 0 foundations complete).

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Do not guess the cause from the workflow name alone.

## Checks
- Verified on disk: python -m harness.run_gates passes; pre-commit run --all-files passes.
- Pending: GitHub Actions on the upcoming PR.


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
