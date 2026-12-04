# Handoff

## Current repository state
- Latest branch: simple-catalogs
- Latest commit: 10f71b7 (or later on this branch)
- PR: #16 Add failure, principles, secrets, and catalog-meta data files
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data, Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check.
- Remaining open Milestone 0 items: disagreeable harness, disagreeable crawl, multi-source pipeline, safeguards for common failure modes, coordination layer entry, multi-user agnostic requirement, output-format selection rules.

## Checks
- Verified on disk: python -m harness.run_gates passes; pre-commit run --all-files passes.
- Pending: GitHub Actions re-run on the latest commit.

## Fresh-session starter
Start a new conversation with this block:

```
Repository: markprovenzano/mprovenAI
Read PLAN.md, GLOSSARY.md, and HANDOFF.md first.
Single 6-step loop. Zero new architecture layers. Models appear only as selectable catalog entries.
Next open Milestone 0 items: disagreeable harness, disagreeable crawl, multi-source pipeline.
Run python -m harness.run_gates and pre-commit run --all-files before opening a PR.
Use positive framing. Update PLAN.md and GLOSSARY.md in the same change as any new domain term.
```
