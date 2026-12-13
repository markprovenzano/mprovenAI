# Handoff

## Current repository state
- Latest merged `main` commit: `1629c0c24a8230cd45c58b2f6cca28703c76b315`.
- Active branch: `feat/lift-roadmap-cap-and-queue-zero-prereq-onboarding` (lifts the fixed 12-slice count bound on `catalogs/roadmap.json`, raises `roadmap.json` curation bounds in `catalogs/meta.json` to `max_recommended_lines: 600` and `max_recommended_entries: 30`, queues the planned `zero-prereq-onboarding-and-runtime-discovery` slice in `catalogs/roadmap.json`, and replaces fixed `<= 12` slice and `<= 350` line test assertions in `tests/test_roadmap_catalog.py` and `tests/test_roadmap_archiving.py` with structural invariants verifying multi-slice growth above 12 slices while preserving completed-slice archiving).
- `complexity_cap.grandfathered_line_caps` is empty. Zero Python modules under `src/` and `adapters/` are grandfathered. Every module sits at or under the 400-line cap (largest: `src/mprovenAI/projection/project.py`, 394 lines).
- `catalog_onboarding_and_retention_gate.grandfathered_catalog_line_caps` holds 2 catalogs: `gates.json` (1030 lines, recorded cap 1052) and `tools.json` (1025 lines, recorded cap 1025).
- The forward roadmap is a slug-keyed DAG (`catalogs/roadmap.json`: 13 open slices, 358 lines, with `live-multimodel-drafter-checker-loop` marked `in_progress` and `zero-prereq-onboarding-and-runtime-discovery` queued as `planned`). `catalogs/roadmap_completed.json` holds 22 completed slices, keeping legacy dotted milestone ids together with archived slugs. Dependencies resolve across both catalogs.
- `select_next_roadmap_slice(Path("."))` ranks `shard-oversized-catalogs` (0.752, ready) and `sandboxed-tool-execution-boundary` (0.710, ready) first, followed by `zero-prereq-onboarding-and-runtime-discovery` (effective 0.370, raw 0.870, `immediate` tier waiting on `live-multimodel-drafter-checker-loop`). With `include_in_progress=True`, `live-multimodel-drafter-checker-loop` (0.881, ready) ranks first.
- `src/mprovenAI/harness/` public facades and focused subpackages: `harness.py` with `loop/`; `runtime_policy.py` with `policy/`; `routing.py` with `routing_engine/`; `gates.py`, `code_checks.py` with `code_check_rules/`, `catalog_hygiene.py` with `catalog_hygiene_checks/`, `run_gates.py` with `gate_runners/`; `skills.py` with `skill_engine/`; `onboarding.py` with `onboarding_engine/`; plus `validate.py`, `reflect_readme.py`, and `handlers/`.
- Adapter facades `contracts.py`, `transport.py`, `secrets.py`, `onboarding.py`, and `model_check.py` stay thin. Focused helpers live in `contract_parts/`, `transport_parts/`, `secret_parts/`, `onboarding_parts/`, and `model_check_parts/` (including `slot_resolution.py`, `evaluation.py`, and `gate_loop.py`).
- Live slice inventories live only in `catalogs/roadmap.json` and `catalogs/roadmap_completed.json`. Forward ranking and completed history stay in those catalogs. Call `select_next_roadmap_slice` to read the highest-ranked open slice.
- Permanent decisions stay in their owning catalogs: the deterministic 6-step harness and atomic disk **Ledger** in `catalogs/loop_topologies.json` (`deterministic_six_step`) and `catalogs/memory.json` (`disk_ledger_default`), selected by `catalogs/harnesses.json`; the `src/mprovenAI/` layout and pure `projection/` boundary in `module_boundary_check` inside `catalogs/gates.json`; external `adapters/` isolation and edge-only `secret://` resolution in `catalogs/secrets.json` and that same boundary gate.

## End-user quick-start & Ollama / secret checklist
Full step-by-step instructions live in `docs/architecture.md` ("End-User Setup Walkthrough (Point A to Point B)"). Summary for fresh runs:
1. Activate `.venv` and confirm baseline gates pass (`PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`).
2. Explicitly check Ollama readiness via `adapters.assess_ollama_readiness(models_catalog, secrets_catalog=secrets_catalog)` (or `ollama list`) rather than assuming Ollama is running:
   - Local Ollama running: use `local_cpu_fast`, `local_gpu_default`, or `local_gpu_reasoning` with zero API keys (both `http://localhost:11434` and `http://localhost:11434/v1` probe cleanly across `/v1/models`, `/api/tags`, `/models`, and `/`).
   - Alternate local server running (LM Studio, vLLM, llama.cpp): use `local_openai_compatible_workstation` or `local_vllm_high_throughput`.
   - Cloud or fallback path: pick a provider-ready catalog slot (`cloud_nvidia_nim_default` defaulting to `nvidia/nemotron-3.5-super-vl-120b-a12b`, `cloud_groq_fast`, `cloud_openai_compatible_direct`, `cloud_fast_routine_routed`, `cloud_reasoning_high_stakes`, or `coordination_routed_default`) with minimal overrides backed by `catalogs/secrets.json` and centralized setup instructions in `catalogs/onboarding_profiles.json`.
3. Choose an external secret store outside Git, catalogs, logs, and telemetry (all raw credentials stay behind `SecretValue` and `secret://`):
   - Bitwarden (preferred, `secret://bitwarden/<scope>/<key_name>`): `bw login`, `bw unlock` (export `BW_SESSION`), store item `mprovenAI/<scope>/<key_name>`.
   - OS Keyring (desktop fast path, `secret://os_keyring/<scope>/<key_name>`): `pip install keyring`, `python -m keyring set mprovenAI:<scope> <key_name>`.
   - Ephemeral shell environment (`local_env`, zero-install fast path, `secret://local_env/<scope>/<key_name>`): export `MPROVENAI_SECRET_<SCOPE>_<KEY_NAME>` strictly in your current shell session.
4. Run redacted checks (`verify_guided_secret_onboarding`, `verify_guided_model_onboarding`), inspect drafter vs. mismatch-checker runs read-only via `python -m adapters.model_check --list-slots`, `--slot <slot_id> --checker-slot <slot_id> --checker-endpoint <url>`, or `--gate-loop --delegation-tier <tier>`, and execute microsteps via `build_live_execution_handler`.

## Key design decisions for fresh sessions
- Normalized core vs. companion catalogs: `catalogs/models.json` stays lean and ML-prepared for core slot identity, routing, and transport attributes, while declarative **Capability labels** live in `catalogs/model_capabilities.json` and per-entity onboarding profiles for both `models.json` and `secrets.json` live centrally in `catalogs/onboarding_profiles.json`.
- Declarative **Catalog normalization gate**: `catalog_normalization_gate` evaluates `normalization_policy` directly from `catalogs/gates.json` so domain catalogs stay free of embedded onboarding workflow definitions and retired inline fields, preset `payload_template` blocks match normalized schemas, and companion catalogs uphold strict foreign-key referential integrity.
- Database-first catalogs: entity catalogs stay in third normal form (explicit primary keys and foreign keys, flat typed fields for deterministic-gate masking and RL/ML scoring). Runtime indexes are derived at read time. Static catalogs stay separate from append-only runtime telemetry and roadblock logs so storage can graduate behind `adapters/` when roadmap scale triggers fire.
- Guided onboarding: `src/mprovenAI/harness/onboarding.py` (focused helpers in `onboarding_engine/`) emits schema-validated companion drafts, and `draft_planned_candidate_batch` validates `"planned"` candidates with zero mutations to active catalogs.
- Layered purity intact: `src/mprovenAI/projection/` remains strictly pure and `adapters/` remains isolated outside `src/mprovenAI/` under `module_boundary_check`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Local checks verified on `feat/lift-roadmap-cap-and-queue-zero-prereq-onboarding` (branched from `main` `1629c0c24a8230cd45c58b2f6cca28703c76b315`): `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates` passes (exit code 0, 211 PASS lines, 0 HIT lines, including `PASS complexity_cap (143 files)`, `PASS module_boundary_check`, `PASS static_security_scan (143 files)`, `PASS catalog_onboarding_and_retention_gate (protected=21, split_candidates=['gates.json', 'tools.json'])`, `PASS roadmap_archiving_gate (active=13, completed=22)`, `PASS skill_contracts_check`, and `PASS dev_preflight_check`); `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v` passes (exit code 0, 222 tests, 220 passed, 2 opt-in live skipped, 0 failed); `coverage run -m unittest discover -s tests -v && coverage report -m --fail-under=80` passes (exit code 0, 87% branch+line coverage); `pre-commit run --all-files` passes across all 6 hooks (`ruff`, `ruff-format`, `mypy`, `vulture` serial, `deptry`, `deterministic-gates`).
- Pending remote checks: remote GitHub Actions CI (`gates-and-tests`, including Gitleaks and Codecov) on `feat/lift-roadmap-cap-and-queue-zero-prereq-onboarding` and PR review.

## Housekeeping items for the next builder
- Reorganize chronological `tests/test_milestone5_slice_5_*.py` modules by domain so small models locate relevant tests in one hop.

## Transition note
A fresh session builds from `main` after `feat/lift-roadmap-cap-and-queue-zero-prereq-onboarding` merges (or runs `MPROVENAI_RUN_LIVE_SMOKE=1` on an operator machine with Ollama or external secrets configured to close out live smoke evidence before archiving `live-multimodel-drafter-checker-loop` and unblocking `zero-prereq-onboarding-and-runtime-discovery`). Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `docs/catalogs-and-ingestion.md`, `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, `catalogs/loop_topologies.json`, `catalogs/harnesses.json`, `catalogs/gates.json`, `catalogs/secrets.json`, `catalogs/principles.json`, and `PLAN.md` first. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block once `feat/lift-roadmap-cap-and-queue-zero-prereq-onboarding` merges into `main`:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, docs/catalogs-and-ingestion.md, catalogs/roadmap.json, catalogs/roadmap_completed.json, catalogs/loop_topologies.json, catalogs/harnesses.json, catalogs/gates.json, catalogs/secrets.json, catalogs/principles.json, and PLAN.md first.
Mission: autonomous, multi-model software design and self-improvement for non-technical users. Local GPU models and cloud models draft and cross-check one another inside deterministic gates.
Core code lives in src/mprovenAI/ (harness/ facades plus focused subpackages loop/, policy/, routing_engine/, gate_runners/, catalog_hygiene_checks/, code_check_rules/, skill_engine/, and onboarding_engine/, plus pure projection/) with isolated adapters/ facades (contracts.py, transport.py, secrets.py, onboarding.py, model_check.py) and focused helpers in contract_parts/, transport_parts/, secret_parts/, onboarding_parts/, and model_check_parts/. complexity_cap enforces McCabe <= 10 and max_file_lines 400. grandfathered_line_caps is empty across src/ and adapters/. grandfathered_catalog_line_caps holds gates.json and tools.json. The forward roadmap is a slug-keyed DAG (13 open slices). Entity catalogs stay in third normal form; static docs point at catalogs/roadmap.json and catalogs/roadmap_completed.json instead of mirroring slice lists. select_next_roadmap_slice ranks shard-oversized-catalogs, sandboxed-tool-execution-boundary, and zero-prereq-onboarding-and-runtime-discovery top three among planned slices (with live-multimodel-drafter-checker-loop in_progress).
Open the highest-ranked slice from catalogs/roadmap.json (and fold in the small housekeeping items listed in HANDOFF.md when convenient). Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, coverage with --fail-under=80, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
