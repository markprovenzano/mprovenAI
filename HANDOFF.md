# Handoff

## Current repository state
- Latest branch: main (at 9601379 Merge pull request #18 from markprovenzano/add-failure-mode-safeguards)
- Latest verified merge: PR #18 merged, add-failure-mode-safeguards deleted
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check, failure-mode safeguard check, output-format selection check.
- Remaining open Milestone 0 items: disagreeable harness, disagreeable crawl, multi-source pipeline, multi-user agnostic requirement, plan agnostic versions of common tooling.

## Checks
- Verified on disk: python -m harness.run_gates passes; pre-commit run --all-files passes.
- Pending: GitHub Actions on the upcoming PR.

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
