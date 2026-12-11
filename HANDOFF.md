# Handoff

## Current repository state
- Latest merged `main` commit: `237997ea6a6a72c12abf776bc54ade50a67bc4d7` (`Decompose the run_gates monolith into focused gate runner modules. (#78)`)
- Active branch: `refactor/decompose-catalog-hygiene-and-size-ratchet` (split `catalog_hygiene.py` into `catalog_hygiene_checks/` and add the `max_file_lines` ratchet on `complexity_cap`)
- Completed foundations archived in `catalogs/roadmap_completed.json`: Milestone 0-4 foundations (PRs #51-#56) and Milestone 5 Slices 5.1 (PR #57), 5.2 (PR #58), 5.3 (PR #59), 5.4 (PR #60), 5.5 (PR #61), 5.6 (PR #62), 5.7 (PR #63), 5.8 (PR #64, `2ec69f3b642dc0d439673a75905d461327fc3724`), 5.8.1 (PR #65, `3b13e252774e1e51122067a7abeca5f16a62c3c5`), 5.8.2 (PR #66, `06fb49269c2a957c24f04a2faedc8b99e75824c6`), 5.8.3 (PR #67, `cb8220193ede94375df2de9a481e4a09b6267b96`), 5.8.4 (PR #68, `c60c1211c0b9b7c38097e12b7e6d5fcb660abe98`), 5.8.5 (PR #69, `86d40cef970048b52038b383e3a9b17991b21c7f`), 5.8.6 (PR #70, `87a304bf102214224fde21c5536c2fd4188bd8a5`), 5.8.7 (PR #71, `c352b323522ed42f85a9558a0a4bdc871d5f6ed1`), 5.8.8 (PR #72, `5b5f4735a0ff8ae9083ab8a8372dbe91ec7556f7`), 5.8.9 (PR #73, `933c7c1ecf711cc60a28142c05805008913a4e82`), and 5.8.10 (PR #74, `48d5c75832f79773f017005e5772236e80d49334`).
- Forward `catalogs/roadmap.json` ranks planned Slice 5.9 (deeper claim-vs.-execution and hallucination verification gates) first, with Slice 5.10 (normalized catalog storage evaluation across SQLite, PostgreSQL, and DuckDB) and Slice 5.11 (RL/ML feature and telemetry separation with live model cross-checking) deferred until their empirical triggers fire.
- This branch keeps permanent decisions in their owning catalogs and splits catalog hygiene into focused checkers:
  1. The deterministic 6-step harness and atomic disk Ledger stay in `catalogs/loop_topologies.json` (`deterministic_six_step`) and `catalogs/memory.json` (`disk_ledger_default`), selected by `catalogs/harnesses.json`.
  2. The `src/mprovenAI/` layout and pure `projection/` boundary stay in `module_boundary_check` inside `catalogs/gates.json`.
  3. External `adapters/` isolation and edge-only `secret://` resolution stay in `catalogs/secrets.json` and that same boundary gate.
  4. `docs/catalogs-and-ingestion.md` lists 24 JSON catalogs under `catalogs/`.
  5. `mprovenAI.harness.catalog_hygiene` stays the public facade. Focused checkers live in `src/mprovenAI/harness/catalog_hygiene_checks/`.
  6. `complexity_cap` also enforces `max_file_lines` 400, with `grandfathered_line_caps` for modules already above that size so the recorded map only tightens.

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
4. Run redacted checks (`verify_guided_secret_onboarding`, `verify_guided_model_onboarding`), inspect drafter vs. mismatch-checker runs read-only via `python -m adapters.model_check --list-slots` / `--slot <slot_id> --checker-slot <slot_id>`, and execute microsteps via `build_live_execution_handler`.

## Key design decisions for fresh sessions
- Normalized core vs. companion catalogs: `catalogs/models.json` stays lean and ML-prepared for core slot identity, routing, and transport attributes, while declarative **Capability labels** live in `catalogs/model_capabilities.json` and per-entity onboarding profiles for both `models.json` and `secrets.json` live centrally in `catalogs/onboarding_profiles.json`.
- Declarative **Catalog normalization gate**: `catalog_normalization_gate` evaluates `normalization_policy` directly from `catalogs/gates.json` so domain catalogs stay free of embedded onboarding workflow definitions and retired inline fields, preset `payload_template` blocks match normalized schemas, and companion catalogs uphold strict foreign-key referential integrity.
- Backward-compatible adapter & harness helpers: `load_model_capabilities_map`, `load_onboarding_profiles_map`, `list_model_slots_by_capability`, `resolve_model_slot_profile`, `list_secret_backend_options`, `validate_secret_ref_setup`, and `adapters/model_check.py` resolve centralized companion catalogs automatically with optional explicit overrides, while `src/mprovenAI/harness/onboarding.py` emits schema-validated companion drafts without inflating core `entry_payload` objects.
- Layered purity intact: `src/mprovenAI/projection/` remains strictly pure and `adapters/` remains isolated outside `src/mprovenAI/` under `module_boundary_check`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `pre-commit run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0); `python -m mprovenAI.harness.run_gates` passes (exit code 0, all 39 active gates, 135 PASS lines, 0 HIT lines, including `PASS catalog_normalization_gate`, `PASS roadmap_archiving_gate (active=3, completed=18)`, `PASS catalog_onboarding_and_retention_gate (protected=21, split_candidates=['gates.json', 'tools.json'])`, `PASS skill_contracts_check` across 11 active skills, `PASS model_activation_gate`, `PASS harness_topology_parity_check`, `PASS module_boundary_check`, `PASS complexity_cap (40 files)`, `PASS static_security_scan (40 files)`, and `PASS dev_preflight_check`); `python -m unittest discover -s tests -v` passes (exit code 0, 204 tests OK with 1 opt-in live smoke test skipped, 0 failures); `coverage run -m unittest discover -s tests -v` + `coverage report -m --fail-under=80` passes (exit code 0, 86% branch+line coverage).
- Pending remote checks: pushing `refactor/decompose-catalog-hygiene-and-size-ratchet`, opening the pull request targeting `main` (`237997ea6a6a72c12abf776bc54ade50a67bc4d7`), remote GitHub Actions CI (`gates-and-tests`, including Gitleaks and Codecov), PR review/merge into `main`.

## Transition note
A fresh session builds from `main` after `refactor/decompose-catalog-hygiene-and-size-ratchet` merges. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `docs/catalogs-and-ingestion.md`, `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, `catalogs/loop_topologies.json`, `catalogs/harnesses.json`, `catalogs/onboarding_presets.json`, `catalogs/onboarding_profiles.json`, `catalogs/model_capabilities.json`, `catalogs/secrets.json`, `catalogs/meta.json`, and `PLAN.md` first. Slices 5.8.9 (`#73`) and 5.8.10 (`#74`) are already archived. Call `select_next_roadmap_slice` to confirm the highest-ranked open slice (Slice 5.9: deeper claim-vs.-execution and hallucination verification gates), and keep Slices 5.10 and 5.11 deferred until their empirical triggers fire. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block once `refactor/decompose-catalog-hygiene-and-size-ratchet` merges into `main`:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, docs/catalogs-and-ingestion.md, catalogs/roadmap.json, catalogs/roadmap_completed.json, catalogs/loop_topologies.json, catalogs/harnesses.json, catalogs/onboarding_presets.json, catalogs/onboarding_profiles.json, catalogs/model_capabilities.json, catalogs/secrets.json, catalogs/meta.json, and PLAN.md first.
Core code lives in src/mprovenAI/ (`harness/` including `runtime_policy.py` with focused helpers in `policy/`, `routing.py`, `catalog_hygiene.py` with focused checkers in `catalog_hygiene_checks/`, `run_gates.py` with `gate_runners/`, `skills.py`, and `onboarding.py` with `draft_planned_candidate_batch`, plus pure `projection/`) with isolated protocol contracts (`adapters/contracts.py`), multi-backend secret resolvers (`adapters/secrets.py`), explicit Ollama readiness prompting and slot capability helpers (`adapters/onboarding.py`: `list_model_slots_by_capability`, `resolve_model_slot_profile`), read-only model-check monitoring (`adapters/model_check.py`: `run_model_check`, `run_drafter_and_checker`), and GenericCatalogModelAdapter (`adapters/transport.py`) under `adapters/`. `complexity_cap` enforces McCabe <= 10 and `max_file_lines` 400 with `grandfathered_line_caps` for modules already above that size. `catalogs/models.json` stays lean and ML-prepared (with `cloud_nvidia_nim_default` defaulting to `nvidia/nemotron-3.5-super-vl-120b-a12b`), while declarative `capability_labels` live in `catalogs/model_capabilities.json` and centralized per-entity onboarding profiles live in `catalogs/onboarding_profiles.json`, enforced by `catalog_normalization_gate`. The grouped catalog map in docs/catalogs-and-ingestion.md lists all 24 JSON catalogs. Zero new architecture layers.
Completed slices archived in catalogs/roadmap_completed.json: Milestone 5 Slices 5.1 (#57) through 5.8.10 (#74), including Slice 5.8.9 (#73, 933c7c1ecf711cc60a28142c05805008913a4e82) and Slice 5.8.10 (#74, 48d5c75832f79773f017005e5772236e80d49334).
Next ranked planned slice in catalogs/roadmap.json is Slice 5.9 (deeper claim-vs.-execution and hallucination verification gates), with Slice 5.10 (normalized catalog storage evaluation across SQLite, PostgreSQL, and DuckDB) and Slice 5.11 (RL/ML feature and telemetry separation with live model cross-checking) deferred until empirical triggers fire.
Open Slice 5.9 from catalogs/roadmap.json. Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
