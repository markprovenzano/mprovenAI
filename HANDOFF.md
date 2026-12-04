# Handoff

## Current repository state
- Latest branch: main (at f0bd84d4cc6fcd9f39429b3803cf9bcbb560341e); working branch add-coordination-catalog
- Latest verified merge: PR #16 merged, simple-catalogs deleted
- Completed Milestone 0 slices: domain-term check, history check, source-of-truth drift check, same-commit source-of-truth check, file-relationship catalog, Choice catalog as data (including coordination layers), Tools catalog as data, failure/principles/secrets/meta catalogs, PR template and metadata check, projected-prompt history check, handoff check.
- Remaining open Milestone 0 items: disagreeable harness, disagreeable crawl, multi-source pipeline, safeguards for common failure modes, multi-user agnostic requirement, output-format selection rules, plan agnostic versions of common tooling.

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
