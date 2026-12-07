# Handoff

## Current repository state
- Latest merged `main` commit: `ec1f627` (`Implement Milestone 5 Slice 5.6: catalog-driven transport adapter, pacing/usage policies, skills retirement, and docs (#62)`)
- Active Milestone 5 Slice 5.7 branch: `feat/milestone5-slice-5-7-adr-catalogs`
- Completed Milestone 0-4 foundations (PRs #51-#56), Milestone 5 Slice 5.1 (PR #57), Milestone 5 Slice 5.2 (PR #58), Milestone 5 Slice 5.3 (PR #59), Milestone 5 Slice 5.4 (PR #60), Milestone 5 Slice 5.5 (PR #61), and Milestone 5 Slice 5.6 (PR #62).
- Implemented Milestone 5 Slice 5.7 on `feat/milestone5-slice-5-7-adr-catalogs`:
  1. **Loop topology catalog** (`catalogs/loop_topologies.json` + `catalogs/schemas/loop_topologies.json`): defined selectable loop topologies (`deterministic_six_step`, `read_only_five_step_review`, `telemetry_seven_step`, `human_gated_seven_step`, `adversarial_eight_step`, `crawling_audit_seven_step`, `council_nine_step_arbitration`) so the classic 6-step harness loop operates as one selectable catalog entry alongside alternative step sequences and control-plane modes.
  2. Dynamic loop topology wiring in `src/mprovenAI/harness/runtime_policy.py` and `src/mprovenAI/harness/harness.py`: added `load_loop_topologies_catalog` and `resolve_loop_topology`, linked `default_loop_topology_id` across `catalogs/harnesses.json`, added `loop_topology_id` to `catalogs/schemas/goal_context.json` and `catalogs/schemas/rl_trajectory_record.json`, and updated `build_execution_sequence`, `run_step`, and `run_loop` to select topologies dynamically while preserving locked deterministic safety invariants and disk **Ledger** crash-safety.
  3. **Catalog-backed ADR** mechanism (`catalogs/adrs.json`, `catalogs/schemas/adrs.json`, and `docs/adr/0001..0003.md`): transitioned ADRs `0001`, `0002`, and `0003` from static deferral to `review_disposition: "catalog_backed"` with explicit `option_catalogs` linking loop topologies, state/Ledger/projection profiles, harness/routing/resilience policies, and secret/model/telemetry adapters.
  4. Gate enforcement in `src/mprovenAI/harness/code_checks.py`, `src/mprovenAI/harness/run_gates.py`, and `catalogs/gates.json`: registered `loop_topologies.json` in `catalog_integrity_check`, extended `validate_adrs_catalog_sync` and `adr_presence_check` to verify every ADR option catalog against its Draft 2020-12 schema, option membership, and ADR markdown references, and added `resolve_adr_option` for dynamic lookup.
  5. Added unit tests in `tests/test_milestone5_slice_5_7.py`, updated affected assertions in `tests/test_milestone5_slice_5_5.py`, `tests/test_milestone5_slice_5_6.py`, and `tests/test_roadmap_catalog.py`, and synchronized `docs/architecture.md`, `GLOSSARY.md`, `catalogs/roadmap.json`, and `HANDOFF.md`.

## Key Slice 5.7 design decisions for fresh sessions
- **Catalog-backed ADR** options replace static deferral: ADRs `0001`, `0002`, and `0003` remain `Proposed` on disk awaiting human review under the **ADR human gate**, while `catalogs/adrs.json` maps every architectural dimension to strict Draft 2020-12 option catalogs (`option_catalogs`) so profiles, callers, and future RL loops adjust options dynamically rather than locking in prematurely.
- **Loop topology catalog** replaces hardcoded singleton loops: `deterministic_six_step` is one selectable entry in `catalogs/loop_topologies.json` alongside read-only, telemetry, human-gated, adversarial, crawling-audit, and council topologies; `_validate_stage_sequence` guarantees core deterministic safety invariants (`load_state -> project_context -> pre_call_gates -> invoke_handler -> post_call_gates` ahead of any commit) remain locked across every topology.
- Layered purity intact: `src/mprovenAI/projection/` stays strictly pure with zero harness, skill, adapter, I/O, or network imports, and `adapters/` remains isolated outside `src/mprovenAI/` per `module_boundary_check`.
- Forward roadmap alignment: `catalogs/roadmap.json` marks Slice 5.6 `completed` (`#62`), Slice 5.7 `in_progress`, and preserves planned Slices 5.8 (large-scale model/skill/tool onboarding & capability labeling) and 5.9 (deeper claim-vs.-execution and hallucination verification gates).

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `.venv\Scripts\pre-commit.exe run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0); `.venv\Scripts\python.exe -m mprovenAI.harness.run_gates` passes (exit code 0, all 36 active gates including `PASS catalog_integrity_check (catalogs\loop_topologies.json)`, `PASS adr_presence_check (catalogs/adrs.json)`, `PASS adr_presence_check (catalog-backed ADR options)`, `PASS module_boundary_check`, `PASS complexity_cap (18 files)`, `PASS static_security_scan (18 files)`, and `PASS dev_preflight_check`); `.venv\Scripts\coverage.exe run -m unittest discover -s tests -v; if ($LASTEXITCODE -eq 0) { .venv\Scripts\coverage.exe report -m --fail-under=80 }` passes (exit code 0, 145 tests OK, 87% branch+line coverage).
- Pending remote checks: pushing `feat/milestone5-slice-5-7-adr-catalogs`, remote GitHub Actions CI (`gates-and-tests`, including Gitleaks and Codecov), Slice 5.7 PR review/merge into `main`, and human review of catalog-backed ADR options under the **ADR human gate**.

## Transition note
A fresh session builds from `main` after Slice 5.7 merges. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `catalogs/roadmap.json`, `catalogs/adrs.json`, `catalogs/loop_topologies.json`, and `PLAN.md` first. Subsequent slices proceed into planned Slices 5.8 (large-scale model/skill/tool onboarding & capability labeling) and 5.9 (deeper claim-vs.-execution & hallucination verification), alongside live local/routed model runs feeding empirical trajectory data back into catalog-backed ADR option priors. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block once Slice 5.7 is merged into `main`:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, catalogs/roadmap.json, catalogs/adrs.json, catalogs/loop_topologies.json, and PLAN.md first.
Core code lives in src/mprovenAI/ (`harness/` and pure `projection/`) with isolated protocol contracts and GenericCatalogModelAdapter under `adapters/`, `catalogs/skills.json` as the sole single source of truth for skills, `catalogs/loop_topologies.json` exposing selectable microstep loop topologies, `catalogs/adrs.json` mapping ADRs 0001-0003 to catalog-backed selectable option sets validated by `adr_presence_check`, active `runtime_secret_redaction_gate` and `model_activation_gate`, and strict Draft 2020-12 JSON schemas under catalogs/schemas/. Zero new architecture layers.
Milestone 5 Slices 5.1 (PR #57), 5.2 (PR #58), 5.3 (PR #59), 5.4 (PR #60), 5.5 (PR #61), 5.6 (PR #62), and 5.7 (`feat/milestone5-slice-5-7-adr-catalogs`) are complete.
Next planned slices in catalogs/roadmap.json are Slice 5.8 (large-scale model/skill/tool catalog onboarding and capability labeling) and Slice 5.9 (deeper claim-vs.-execution and hallucination verification gates).
Record Slice 5.7's merged PR reference as completed in catalogs/roadmap.json when starting the next slice. Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
