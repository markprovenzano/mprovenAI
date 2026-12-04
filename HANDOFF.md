# Handoff

## Current repository state
- Latest branch: main (at e0c27fe Merge pull request #22 from markprovenzano/design-disagreeable-harness)
- Latest verified merge: PR #22 merged, design-disagreeable-harness deleted
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check, multi-user agnostic requirement, agnostic tooling contracts, disagreeable harness design, disagreeable crawl design.
- Remaining open Milestone 0 items: multi-source pipeline.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue before pushing. Do not guess the cause from the workflow name alone.

## Checks
- Verified on disk: python -m harness.run_gates passes; pre-commit run --all-files passes.
- Pending: GitHub Actions on the upcoming PR.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries.
Next open Milestone 0 item: multi-source pipeline.
Run python -m harness.run_gates and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
A fresh builder session continues from the latest main commit on disk.
```
