# Handoff

## Current repository state
- Latest merged `main` commit: `c60c1211c0b9b7c38097e12b7e6d5fcb660abe98` (`Implement Milestone 5 Slice 5.8.4: live local/cloud execution and multi-tier delegation (#68)`)
- Active branch: `feat/milestone5-walkthrough-ollama-and-secrets` (Milestone 5 Slice 5.8.5)
- Completed foundations archived in `catalogs/roadmap_completed.json`: Milestone 0-4 foundations (PRs #51-#56) and Milestone 5 Slices 5.1 (PR #57), 5.2 (PR #58), 5.3 (PR #59), 5.4 (PR #60), 5.5 (PR #61), 5.6 (PR #62), 5.7 (PR #63), 5.8 (PR #64, `2ec69f3b642dc0d439673a75905d461327fc3724`), 5.8.1 (PR #65, `3b13e252774e1e51122067a7abeca5f16a62c3c5`), 5.8.2 (PR #66, `06fb49269c2a957c24f04a2faedc8b99e75824c6`), 5.8.3 (PR #67, `cb8220193ede94375df2de9a481e4a09b6267b96`), and 5.8.4 (PR #68, `c60c1211c0b9b7c38097e12b7e6d5fcb660abe98`).
- Implemented end-user setup walkthrough, explicit Ollama readiness prompting, and multi-backend secret resolvers on `feat/milestone5-walkthrough-ollama-and-secrets`:
  1. Archived Slice 5.8.4 (`#68`, `c60c1211c0b9b7c38097e12b7e6d5fcb660abe98`) into `catalogs/roadmap_completed.json`, recorded Slice 5.8.4 provenance in `roadmap_archiving_gate.archive_policy.required_completed_entries` in `catalogs/gates.json`, and opened Slice 5.8.5 (`in_progress`) in `catalogs/roadmap.json`.
  2. Added declarative `preference_rank`, `recommended_tier`, and `recommended_use_case` fields in `catalogs/schemas/secrets.json` and `catalogs/secrets.json`, activating `bitwarden` (`preferred`, rank 1) alongside `os_keyring` and `local_env` (`fast_path`, ranks 2–3) while keeping `openbao` and `infisical` (`enterprise`, planned) selectable with zero hardcoded backend choices in core Python. Updated `catalogs/onboarding_presets.json`, `catalogs/models.json`, and `catalogs/adrs.json` (ADR `0003` default `bitwarden`) to match.
  3. Added isolated `adapters/secrets.py` implementing stdlib-only `BitwardenSecretResolver` (safe `bw` CLI runner with `shell=False` and vault status checks), `OsKeyringSecretResolver` (lazy optional `keyring` resolution), `list_secret_backend_options`, and `build_default_secret_resolver_registry` keeping raw credentials strictly behind `SecretValue` and opaque `secret://` URIs.
  4. Added explicit Ollama readiness prompting (`assess_ollama_readiness`) and non-technical walkthrough composition (`build_end_user_setup_walkthrough`) in `adapters/onboarding.py` (checking Ollama availability explicitly rather than assuming it is running, offering local Ollama, alternate local OpenAI-compatible server, and cloud/fallback paths cleanly), upgraded `verify_guided_secret_onboarding` with multi-backend lookup hints, and wired `build_default_secret_resolver_registry` into `build_live_execution_handler`.
  5. Added the plain-English Point A to Point B End-User Setup Walkthrough in `docs/architecture.md` and synchronized `GLOSSARY.md`, `README.md`, `docs/adr/0003-adapters-boundary-and-secret-resolution.md`, `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, and `HANDOFF.md`.

## End-user quick-start & Ollama / secret checklist
Full step-by-step instructions live in `docs/architecture.md` ("End-User Setup Walkthrough (Point A to Point B)"). Summary for fresh runs:
1. Activate `.venv` and confirm baseline gates pass (`PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`).
2. Explicitly check Ollama readiness via `adapters.assess_ollama_readiness(models_catalog, secrets_catalog=secrets_catalog)` (or `ollama list`) rather than assuming Ollama is running:
   - Local Ollama running: use `local_gpu_default` or `local_cpu_fast` with zero API keys.
   - Alternate local server running (LM Studio, vLLM, llama.cpp): use `local_openai_compatible_workstation` or `local_vllm_high_throughput`.
   - Cloud or fallback path: pick a cataloged cloud slot (`cloud_fast_routine_routed`, `cloud_reasoning_high_stakes`, `coordination_routed_default`) with `endpoint_url_overrides` and configure an external secret backend from `catalogs/secrets.json`.
3. Choose an external secret store outside Git, catalogs, logs, and telemetry (all raw credentials stay behind `SecretValue` and `secret://`):
   - Bitwarden (preferred, `secret://bitwarden/<scope>/<key_name>`): `bw login`, `bw unlock` (export `BW_SESSION`), store item `mprovenAI/<scope>/<key_name>`.
   - OS Keyring (desktop fast path, `secret://os_keyring/<scope>/<key_name>`): `pip install keyring`, `python -m keyring set mprovenAI:<scope> <key_name>`.
   - Ephemeral shell environment (`local_env`, zero-install fast path, `secret://local_env/<scope>/<key_name>`): export `MPROVENAI_SECRET_<SCOPE>_<KEY_NAME>` strictly in your current shell session.
4. Run redacted checks (`verify_guided_secret_onboarding`, `verify_guided_model_onboarding`) and execute a first microstep via `build_live_execution_handler`.

## Key design decisions for fresh sessions
- Explicit Ollama readiness prompting: `assess_ollama_readiness` defaults to `status: "prompt_required"` (`ollama_assumed_running: False`) when caller intent or probe state is unset, offering local Ollama, start-Ollama, alternate local server, and cloud fallback paths cleanly.
- Catalog-driven secret backend selection: `catalogs/secrets.json` drives ordering via `preference_rank` and `recommended_tier` (`bitwarden` preferred; `os_keyring` and `local_env` fast paths), consumed dynamically by `list_secret_backend_options` and `build_default_secret_resolver_registry` strictly under `adapters/`.
- Layered purity intact: `src/mprovenAI/projection/` remains strictly pure and `adapters/` (including `adapters/secrets.py`) remains isolated outside `src/mprovenAI/` under `module_boundary_check`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `.venv\Scripts\pre-commit.exe run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0); `.venv\Scripts\python.exe -m mprovenAI.harness.run_gates` passes (exit code 0, all 39 active gates including `PASS roadmap_archiving_gate (active=3, completed=12)`, `PASS catalog_onboarding_and_retention_gate (protected=20, split_candidates=['gates.json', 'tools.json'])`, `PASS skill_contracts_check` across 11 active skills, `PASS model_activation_gate`, `PASS harness_topology_parity_check`, `PASS adr_presence_check (catalog-backed ADR options)`, `PASS module_boundary_check`, `PASS complexity_cap (22 files)`, `PASS static_security_scan (22 files)`, and `PASS dev_preflight_check`); `.venv\Scripts\coverage.exe run -m unittest discover -s tests -v; if ($LASTEXITCODE -eq 0) { .venv\Scripts\coverage.exe report -m --fail-under=80 }` passes (exit code 0, 190 tests OK with 1 opt-in live smoke test skipped by default, 86% branch+line coverage).
- Pending remote checks: pushing `feat/milestone5-walkthrough-ollama-and-secrets`, opening the pull request targeting `main` (`c60c1211c0b9b7c38097e12b7e6d5fcb660abe98`), remote GitHub Actions CI (`gates-and-tests`, including Gitleaks and Codecov), PR review/merge into `main`, and human review of catalog-backed ADRs `0001`–`0003` under the **ADR human gate**.

## Transition note
A fresh session builds from `main` after `feat/milestone5-walkthrough-ollama-and-secrets` merges. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, `catalogs/adrs.json`, `catalogs/loop_topologies.json`, `catalogs/onboarding_presets.json`, `catalogs/secrets.json`, `catalogs/meta.json`, and `PLAN.md` first. Archive Slice 5.8.5 with its merged PR reference into `catalogs/roadmap_completed.json` when starting the next slice, call `select_next_roadmap_slice` to confirm the highest-ranked open slice (Slice 5.9: deeper claim-vs.-execution and hallucination verification gates), and keep Slice 5.10 deferred until scale triggers fire. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block once `feat/milestone5-walkthrough-ollama-and-secrets` merges into `main`:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, catalogs/roadmap.json, catalogs/roadmap_completed.json, catalogs/adrs.json, catalogs/loop_topologies.json, catalogs/onboarding_presets.json, catalogs/secrets.json, catalogs/meta.json, and PLAN.md first.
Core code lives in src/mprovenAI/ (`harness/` including `runtime_policy.py`, `routing.py`, `catalog_hygiene.py`, `skills.py`, and `onboarding.py`, plus pure `projection/`) with isolated protocol contracts (`adapters/contracts.py`), multi-backend secret resolvers (`adapters/secrets.py`: BitwardenSecretResolver, OsKeyringSecretResolver, build_default_secret_resolver_registry, list_secret_backend_options), explicit Ollama readiness prompting and walkthrough helpers (`adapters/onboarding.py`: assess_ollama_readiness, build_end_user_setup_walkthrough, build_live_execution_handler), and GenericCatalogModelAdapter (`adapters/transport.py`) under `adapters/`. `catalogs/secrets.json` ranks selectable secret backends declaratively (`bitwarden` preferred; `os_keyring` and `local_env` fast paths), `catalogs/routers.json` and `catalogs/models.json` drive multi-tier delegation declaratively, `catalogs/skills.json` serves as the sole single source of truth for skills, `catalogs/onboarding_presets.json` provides plain-English guided presets, `catalogs/loop_topologies.json` serves as the sole single source of truth for loop stage sequences, `catalogs/adrs.json` resolves catalog-backed ADR options dynamically, `catalogs/meta.json` enforces catalog/entry onboarding and long-term retention protection, and `catalogs/roadmap.json` ranks open slices dynamically alongside `catalogs/roadmap_completed.json`. Zero new architecture layers.
Completed slices archived in catalogs/roadmap_completed.json: Milestone 5 Slices 5.1 (#57), 5.2 (#58), 5.3 (#59), 5.4 (#60), 5.5 (#61), 5.6 (#62), 5.7 (#63), 5.8 (#64), 5.8.1 (#65), 5.8.2 (#66), 5.8.3 (#67), and 5.8.4 (#68), plus Slice 5.8.5 (`feat/milestone5-walkthrough-ollama-and-secrets`).
Next ranked planned slice in catalogs/roadmap.json is Slice 5.9 (deeper claim-vs.-execution and hallucination verification gates), with Slice 5.10 (normalized catalog storage evaluation across SQLite, PostgreSQL, and DuckDB) deferred until empirical scale triggers fire.
Move Slice 5.8.5 with its merged PR reference into catalogs/roadmap_completed.json when starting the next slice. Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
