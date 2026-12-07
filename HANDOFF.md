# Handoff

## Current repository state
- Latest merged `main` commit: `86d40cef970048b52038b383e3a9b17991b21c7f` (`Implement Milestone 5 Slice 5.8.5: end-user walkthrough, Ollama readiness prompting, and multi-backend secret resolvers (#69)`)
- Active branch: `feat/milestone5-slice-5-8-6-resilient-endpoint-probing` (Milestone 5 Slice 5.8.6)
- Completed foundations archived in `catalogs/roadmap_completed.json`: Milestone 0-4 foundations (PRs #51-#56) and Milestone 5 Slices 5.1 (PR #57), 5.2 (PR #58), 5.3 (PR #59), 5.4 (PR #60), 5.5 (PR #61), 5.6 (PR #62), 5.7 (PR #63), 5.8 (PR #64, `2ec69f3b642dc0d439673a75905d461327fc3724`), 5.8.1 (PR #65, `3b13e252774e1e51122067a7abeca5f16a62c3c5`), 5.8.2 (PR #66, `06fb49269c2a957c24f04a2faedc8b99e75824c6`), 5.8.3 (PR #67, `cb8220193ede94375df2de9a481e4a09b6267b96`), 5.8.4 (PR #68, `c60c1211c0b9b7c38097e12b7e6d5fcb660abe98`), and 5.8.5 (PR #69, `86d40cef970048b52038b383e3a9b17991b21c7f`).
- Implemented resilient catalog-driven endpoint probing and live Ollama smoke hardening on `feat/milestone5-slice-5-8-6-resilient-endpoint-probing`:
  1. Archived Slice 5.8.5 (`#69`, `86d40cef970048b52038b383e3a9b17991b21c7f`) into `catalogs/roadmap_completed.json`, recorded Slice 5.8.5 provenance in `roadmap_archiving_gate.archive_policy.required_completed_entries` in `catalogs/gates.json`, and opened Slice 5.8.6 (`in_progress`) in `catalogs/roadmap.json`.
  2. Added declarative `health_paths` to `catalogs/schemas/models.json`, `catalogs/models.json` (Ollama slots declaring `["/v1/models", "/api/tags", "/models", "/"]` with `api_path: "/v1/chat/completions"`, and OpenAI-compatible/vLLM/cloud slots declaring ordered `["/models", "/v1/models", "/health"]` or `["/models", "/v1/models"]`), and `catalogs/onboarding_presets.json`.
  3. Upgraded `adapters/transport.py`, `adapters/onboarding.py`, and `adapters/__init__.py` with `resolve_probe_paths`, `DEFAULT_HEALTH_PATHS`, `PROBE_FALLBACK_STATUS_CODES`, overlapping-segment URL path joining (supporting both `http://localhost:11434` and `http://localhost:11434/v1` without `/v1/v1` duplication or `/chat/completions` 404s), and 404/405 subpath fallback while halting immediately on 401/403, 5xx, and connection/timeout errors with redacted guidance and `attempted_urls`.
  4. Hardened `test_opt_in_live_local_endpoint_smoke_execution` (supporting bare `http://localhost:11434`, optional `MPROVENAI_LIVE_HEALTH_PATH`, discovered-model defaults, and slot-aligned `delegation_tier` goals) plus added unit tests in `tests/test_live_execution_and_delegation.py` and `tests/test_walkthrough_ollama_and_secrets.py`.
  5. Synchronized `docs/architecture.md`, `GLOSSARY.md`, `README.md`, `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, and `HANDOFF.md` with positive framing throughout.

## End-user quick-start & Ollama / secret checklist
Full step-by-step instructions live in `docs/architecture.md` ("End-User Setup Walkthrough (Point A to Point B)"). Summary for fresh runs:
1. Activate `.venv` and confirm baseline gates pass (`PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`).
2. Explicitly check Ollama readiness via `adapters.assess_ollama_readiness(models_catalog, secrets_catalog=secrets_catalog)` (or `ollama list`) rather than assuming Ollama is running:
   - Local Ollama running: use `local_gpu_default` or `local_cpu_fast` with zero API keys (both `http://localhost:11434` and `http://localhost:11434/v1` probe cleanly across `/v1/models`, `/api/tags`, `/models`, and `/`).
   - Alternate local server running (LM Studio, vLLM, llama.cpp): use `local_openai_compatible_workstation` or `local_vllm_high_throughput`.
   - Cloud or fallback path: pick a cataloged cloud slot (`cloud_fast_routine_routed`, `cloud_reasoning_high_stakes`, `coordination_routed_default`) with `endpoint_url_overrides` and configure an external secret backend from `catalogs/secrets.json`.
3. Choose an external secret store outside Git, catalogs, logs, and telemetry (all raw credentials stay behind `SecretValue` and `secret://`):
   - Bitwarden (preferred, `secret://bitwarden/<scope>/<key_name>`): `bw login`, `bw unlock` (export `BW_SESSION`), store item `mprovenAI/<scope>/<key_name>`.
   - OS Keyring (desktop fast path, `secret://os_keyring/<scope>/<key_name>`): `pip install keyring`, `python -m keyring set mprovenAI:<scope> <key_name>`.
   - Ephemeral shell environment (`local_env`, zero-install fast path, `secret://local_env/<scope>/<key_name>`): export `MPROVENAI_SECRET_<SCOPE>_<KEY_NAME>` strictly in your current shell session.
4. Run redacted checks (`verify_guided_secret_onboarding`, `verify_guided_model_onboarding`) and execute a first microstep via `build_live_execution_handler` (or opt-in live smoke test with `MPROVENAI_RUN_LIVE_SMOKE=1`).

## Key design decisions for fresh sessions
- Catalog- and adapter-configurable probing: `catalogs/models.json` declares `health_paths` per slot and `GenericCatalogModelAdapter` accepts `default_health_paths`, falling back across HTTP 404/405 subpath responses while halting immediately on 401/403 authentication, 5xx server, and connection/timeout errors.
- Overlapping path-segment joining: `_join_endpoint_path` collapses overlapping leading path segments (such as `http://localhost:11434/v1` + `/v1/chat/completions` -> `http://localhost:11434/v1/chat/completions`) so bare root URLs (`http://localhost:11434`) and versioned URLs (`http://localhost:11434/v1`) both work cleanly.
- Layered purity intact: `src/mprovenAI/projection/` remains strictly pure and `adapters/` remains isolated outside `src/mprovenAI/` under `module_boundary_check`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified locally on disk inside `.venv`: `.venv\Scripts\pre-commit.exe run --all-files` passes (`ruff`, `ruff-format`, `mypy`, `vulture`, `deptry`, `deterministic-gates`, exit code 0); `.venv\Scripts\python.exe -m mprovenAI.harness.run_gates` passes (exit code 0, all 39 active gates including `PASS roadmap_archiving_gate (active=3, completed=13)`, `PASS catalog_onboarding_and_retention_gate (protected=20, split_candidates=['gates.json', 'tools.json'])`, `PASS skill_contracts_check` across 11 active skills, `PASS model_activation_gate`, `PASS harness_topology_parity_check`, `PASS adr_presence_check (catalog-backed ADR options)`, `PASS module_boundary_check`, `PASS complexity_cap (22 files)`, `PASS static_security_scan (22 files)`, and `PASS dev_preflight_check`); `.venv\Scripts\coverage.exe run -m unittest discover -s tests -v; if ($LASTEXITCODE -eq 0) { .venv\Scripts\coverage.exe report -m --fail-under=80 }` passes (exit code 0, 191 tests OK with 1 opt-in live smoke test skipped by default, 86% branch+line coverage).
- Pending remote checks: pushing `feat/milestone5-slice-5-8-6-resilient-endpoint-probing`, opening the pull request targeting `main` (`86d40cef970048b52038b383e3a9b17991b21c7f`), remote GitHub Actions CI (`gates-and-tests`, including Gitleaks and Codecov), PR review/merge into `main`, and human review of catalog-backed ADRs `0001`–`0003` under the **ADR human gate**.

## Transition note
A fresh session builds from `main` after `feat/milestone5-slice-5-8-6-resilient-endpoint-probing` merges. Read `docs/architecture.md`, `GLOSSARY.md`, `HANDOFF.md`, `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, `catalogs/adrs.json`, `catalogs/loop_topologies.json`, `catalogs/onboarding_presets.json`, `catalogs/secrets.json`, `catalogs/meta.json`, and `PLAN.md` first. Archive Slice 5.8.6 with its merged PR reference into `catalogs/roadmap_completed.json` when starting the next slice, call `select_next_roadmap_slice` to confirm the highest-ranked open slice (Slice 5.9: deeper claim-vs.-execution and hallucination verification gates), and keep Slice 5.10 deferred until scale triggers fire. Activate `.venv` and run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block once `feat/milestone5-slice-5-8-6-resilient-endpoint-probing` merges into `main`:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, GLOSSARY.md, HANDOFF.md, catalogs/roadmap.json, catalogs/roadmap_completed.json, catalogs/adrs.json, catalogs/loop_topologies.json, catalogs/onboarding_presets.json, catalogs/secrets.json, catalogs/meta.json, and PLAN.md first.
Core code lives in src/mprovenAI/ (`harness/` including `runtime_policy.py`, `routing.py`, `catalog_hygiene.py`, `skills.py`, and `onboarding.py`, plus pure `projection/`) with isolated protocol contracts (`adapters/contracts.py`), multi-backend secret resolvers (`adapters/secrets.py`), explicit Ollama readiness prompting and walkthrough helpers (`adapters/onboarding.py`), and GenericCatalogModelAdapter (`adapters/transport.py` with catalog-driven `health_paths`, 404/405 subpath fallback, and overlapping-segment URL joining) under `adapters/`. `catalogs/secrets.json` ranks selectable secret backends declaratively (`bitwarden` preferred; `os_keyring` and `local_env` fast paths), `catalogs/routers.json` and `catalogs/models.json` drive multi-tier delegation and reachability probing declaratively, `catalogs/skills.json` serves as the sole single source of truth for skills, `catalogs/onboarding_presets.json` provides plain-English guided presets, `catalogs/loop_topologies.json` serves as the sole single source of truth for loop stage sequences, `catalogs/adrs.json` resolves catalog-backed ADR options dynamically, `catalogs/meta.json` enforces catalog/entry onboarding and long-term retention protection, and `catalogs/roadmap.json` ranks open slices dynamically alongside `catalogs/roadmap_completed.json`. Zero new architecture layers.
Completed slices archived in catalogs/roadmap_completed.json: Milestone 5 Slices 5.1 (#57), 5.2 (#58), 5.3 (#59), 5.4 (#60), 5.5 (#61), 5.6 (#62), 5.7 (#63), 5.8 (#64), 5.8.1 (#65), 5.8.2 (#66), 5.8.3 (#67), 5.8.4 (#68), and 5.8.5 (#69), plus Slice 5.8.6 (`feat/milestone5-slice-5-8-6-resilient-endpoint-probing`).
Next ranked planned slice in catalogs/roadmap.json is Slice 5.9 (deeper claim-vs.-execution and hallucination verification gates), with Slice 5.10 (normalized catalog storage evaluation across SQLite, PostgreSQL, and DuckDB) deferred until empirical scale triggers fire.
Move Slice 5.8.6 with its merged PR reference into catalogs/roadmap_completed.json when starting the next slice. Activate `.venv` and run PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates, PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v, and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
