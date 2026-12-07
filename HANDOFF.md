# Handoff

## Current repository state
- Latest merged `main` commit: `b81cbd3` (`Implement Milestone 5 Slice 5.5: adapters boundary, deferred ADRs catalog, redaction/activation gates, and skills cleanup (#61)`)
- Active Milestone 5 Slice 5.6 branch: `feat/milestone5-slice-5-6-catalog-driven-adapter-and-docs`
- Completed Milestone 0-4 foundations (PRs #51-#56), Milestone 5 Slice 5.1 (PR #57), Milestone 5 Slice 5.2 (PR #58), Milestone 5 Slice 5.3 (PR #59), Milestone 5 Slice 5.4 (PR #60), and Milestone 5 Slice 5.5 (PR #61).
- Implemented Milestone 5 Slice 5.6 on `feat/milestone5-slice-5-6-catalog-driven-adapter-and-docs`:
  1. Complete `skills/` retirement into `catalogs/skills.json`: migrated `skills/init-microstep.md` (including `purpose`, `context_requirements`, `output_contract`, `output_schema`, and `exit_condition`) and planned step contracts into inline entries (`file_path: null`) inside `catalogs/skills.json`, deleted `skills/init-microstep.md` and the `skills/` directory, extended `catalogs/schemas/skills.json` and `src/mprovenAI/harness/skills.py` to validate inline `output_contract` and `output_schema` fields, and removed stale `skills/*.md` globs from `catalogs/gates.json`.
  2. **Generic transport adapter** under `adapters/`: implemented stdlib-only `GenericCatalogModelAdapter`, `HttpTransportResponse`, `is_valid_http_endpoint`, and `urllib_http_transport` in `adapters/transport.py` (exported via `adapters/__init__.py`) strictly outside `src/mprovenAI/`, extended `ModelInvocationRequest` and `build_model_request_from_catalog` in `adapters/contracts.py`, and added catalog-driven transport metadata (`upstream_model`, `api_path`, `auth_header`, `auth_scheme`) plus multi-option `local_vllm_high_throughput` alongside Ollama, LiteLLM, and OpenAI-compatible slots in `catalogs/models.json` and `catalogs/schemas/models.json` with zero hardcoded model names or routing choices in Python.
  3. Developer-oriented `README.md` & marker-preserving reflection: rewrote `README.md` to clearly present the catalog-driven, RL-capable, stateless-leaning AI OS direction, disk **Ledger**, schema-validated catalogs, isolated `adapters/` boundary, roadmap source of truth, and `.venv` workflow; updated `src/mprovenAI/harness/reflect_readme.py` to refresh `<!-- BEGIN_REFLECT_STATUS -->` ... `<!-- END_REFLECT_STATUS -->` in-place while keeping full-template fallback compatibility.
  4. Updated `AGENTS.md`, `catalogs/roadmap.json`, `docs/architecture.md`, `GLOSSARY.md`, and `HANDOFF.md`: modernized `AGENTS.md` for catalog-driven selection, RL readiness, roadmap single source of truth, adapter isolation, and balanced skill scoping; marked Slice 5.5 `completed` (`#61`) and Slice 5.6 `in_progress` in `catalogs/roadmap.json`; added planned Slices 5.7 (large-scale model/skill/tool catalog onboarding & capability labeling) and 5.8 (deeper claim-vs.-execution and hallucination verification gates).
  5. Added unit tests in `tests/test_milestone5_slice_5_6.py` and updated `tests/test_roadmap_catalog.py` and `tests/test_skill_and_gate_seed.py`.

## Key Slice 5.6 design decisions for fresh sessions
- Single source of truth for skills: `catalogs/skills.json` holds all active and planned **Skills** inline (`file_path: null`), with the legacy `skills/` directory completely removed; `find_uncataloged_skill_files` remains active in `skill_contracts_check` so any stray markdown file dropped under `skills/` fails immediately.
- Provider-agnostic **Generic transport adapter**: `adapters/transport.py` (`GenericCatalogModelAdapter`) accepts every model name (`upstream_model` or `model_id`), endpoint URL, API path, auth header/scheme, sampling parameter, output schema, and cost rate strictly from `catalogs/models.json` and `ModelInvocationRequest`, keeping `src/mprovenAI/` free of `adapters` imports and keeping `src/mprovenAI/projection/` pure.
- Marker-preserving **README reflection loop**: `src/mprovenAI/harness/reflect_readme.py` updates only the delimited `<!-- BEGIN_REFLECT_STATUS -->` block inside an existing `README.md` so live catalog counts stay current while preserving the full developer guide.
- Forward roadmap expansion: `catalogs/roadmap.json` records planned Slice 5.7 (bulk model/skill/tool onboarding, capability taxonomy labeling, and calibrated `eval_priors`) and Slice 5.8 (deterministic claim-vs.-execution receipts and active `hallucination` failure verification).

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `.venv\Scripts\pre-commit.exe run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0); `.venv\Scripts\python.exe -m mprovenAI.harness.run_gates` passes (exit code 0, all 36 active gates including `PASS skill_contracts_check`, `PASS model_activation_gate`, `PASS runtime_secret_redaction_gate`, `PASS module_boundary_check`, `PASS complexity_cap (18 files)`, `PASS static_security_scan (18 files)`, and `PASS dev_preflight_check`); `.venv\Scripts\coverage.exe run -m unittest discover -s tests -v && .venv\Scripts\coverage.exe report -m --fail-under=80` passes (exit code 0, 129 tests OK, 87% branch+line coverage).
- Pending remote checks: remote GitHub Actions CI (`gates-and-tests`, including Gitleaks and Codecov) on pushed branch `feat/milestone5-slice-5-6-catalog-driven-adapter-and-docs`, Slice 5.6 PR review/merge into `main`, and explicit human approval for candidate **Deferred ADR** entries 0001, 0002, and 0003 under the **ADR human gate**.

## Transition note
A fresh session builds from `main` after Slice 5.6 merges. Candidate ADRs 0001, 0002, and 0003 stay intentionally `Proposed` on disk and tracked as `deferred` in `catalogs/adrs.json` with explicit **Revisit trigger** rules (`slice_status: 5.6 == completed`, live microstep/trajectory sample thresholds, and external secret/prod activation events). Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `catalogs/roadmap.json`, `catalogs/adrs.json`, and `PLAN.md` first. Subsequent slices run live endpoint smoke validation against a local inference server (`local_gpu_default` or `local_vllm_high_throughput`) using `GenericCatalogModelAdapter`, evaluate `catalogs/adrs.json` revisit triggers with empirical data, and proceed into planned Slices 5.7 (large-scale model/skill/tool onboarding & capability labeling) and 5.8 (deeper claim-vs.-execution & hallucination verification). Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block once Slice 5.6 is merged into `main`:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, catalogs/roadmap.json, catalogs/adrs.json, and PLAN.md first.
Core code lives in src/mprovenAI/ (`harness/` and pure `projection/`) with isolated protocol contracts and GenericCatalogModelAdapter under `adapters/`, `catalogs/skills.json` as the sole single source of truth for skills (legacy `skills/` directory retired), `catalogs/adrs.json` tracking deferred ADRs 0001-0003 and revisit triggers, active `runtime_secret_redaction_gate` and `model_activation_gate`, and strict Draft 2020-12 JSON schemas under catalogs/schemas/. Zero new architecture layers. Models and routers appear strictly as selectable, schema-validated catalog entries.
Milestone 5 Slices 5.1 (PR #57), 5.2 (PR #58), 5.3 (PR #59), 5.4 (PR #60), 5.5 (PR #61), and 5.6 (`feat/milestone5-slice-5-6-catalog-driven-adapter-and-docs`) are complete.
Next planned slices in catalogs/roadmap.json are Slice 5.7 (large-scale model/skill/tool catalog onboarding and capability labeling) and Slice 5.8 (deeper claim-vs.-execution and hallucination verification gates), plus live local/routed endpoint smoke validation feeding catalogs/adrs.json revisit triggers.
Record Slice 5.6's merged PR reference as completed in catalogs/roadmap.json when starting the next slice. Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
