# Handoff

## Current repository state
- Latest merged `main` commit: PR #195 (`f346208`, refreshed sanitized `docs/public_snapshot.json` and `README.md`) following PR #194 (`40e3c31`, Overhaul Slice 1: `catalogs/provider_quotas.json`, `adapters/quota_engine/`, `doctor --quota`, and `drain`), PR #193 (`5d2b037`), PR #192 (`a6e905d`), PR #191 (`9b11bb8`), PR #190 (`11ccab6`), and earlier baseline milestones including PR #134 (`8e2e424`).
- Active feature branch: `feat/canonical-model-slot-naming-overhaul` (branched from clean `main` `f346208`, Overhaul Slice 2 of 3), migrating all existing cataloged model slots atomically to canonical `<scope>_<provider>_<endpoint_model_slug>` names with zero-data-loss legacy alias continuity while keeping `thin-local-ui-and-edge-bridge` deferred behind its three `activation_triggers`:
  - Schema & blocking **Canonical model slot naming gate**: extended Draft 2020-12 `catalogs/schemas/models.json` with optional `slot_kind` (`"concrete"`, `"template"`, `"meta_router"`) and `legacy_slot_ids`, added pure-stdlib `src/mprovenAI/harness/code_check_rules/canonical_model_naming.py` (15th and final slot in `code_check_rules/`, exporting `derive_canonical_model_slot_id`, `build_legacy_slot_alias_map`, and `canonical_model_slot_naming_check`), and registered blocking `canonical_model_slot_naming_gate` in `catalogs/gates/03_catalog_and_roadmap_hygiene.json`, `code_checks.py`, `gate_runners/catalog_and_code.py`, and `run_gates.py`.
  - Atomic catalog migration & zero-data-loss alias wiring: migrated all 19 renamed slots across `catalogs/models/*.json`, `catalogs/model_capabilities/*.json`, `catalogs/onboarding_profiles/*.json`, `catalogs/routers.json`, `catalogs/onboarding_presets.json`, `catalogs/roadmap.json`, and `docs/INGESTION_CONTRACT.md` (keeping paused `status_reason` intact and zero `quota_pool_key` on `per_model`/`unlimited` providers), delegated `model_onboard_synth._derive_slot_id` directly to `derive_canonical_model_slot_id`, and wired `build_legacy_slot_alias_map` across `adapters/analytics_parts/normalize.py`, `adapters/quota_parts/compute_cloud_signals.py`, `adapters/model_check_parts/routing_signals.py`, and `adapters/onboarding_parts/model_onboard_exclusions.py`.
  - Drain planner refinements: excluded `slot_kind == "template"` and empty/unset `upstream_model` slots in `adapters/quota_engine/drain_modes.py::select_eligible_drain_models()`, and protected non-expiring scarce-RPD models (`<= scarcity_policy.scarce_rpd_ceiling`) outside Wave 2 (`standard_cloud_wave`) in `adapters/quota_engine/drain_planner.py`, verified by synthetic regressions in `tests/test_canonical_model_slot_naming_and_aliases.py`.
- `complexity_cap` enforces an unconditional `max_file_lines` of 400. Every Python module under `src/` and `adapters/` sits at or under that cap (all new and touched modules sit `<= 350` lines with McCabe `<= 10`).
- `catalog_onboarding_and_retention_gate` enforces unconditional per-shard `max_recommended_lines` caps with `split_candidates=[]`: `catalogs/gates/` (4 shards, 59 gates, 48 active), `catalogs/tools/` (5 shards, 35 tools), `catalogs/models/` (6 shards, 29 slots, all canonical with `slot_kind` and `legacy_slot_ids`), `catalogs/model_capabilities/` (2 shards), `catalogs/onboarding_profiles/` (4 shards), `catalogs/skills/` (3 shards, 23 skills), `catalogs/eval_benchmarks/` (3 shards), and `catalogs/roadmap_completed/` (6 shards, 54 completed slices).
- The forward roadmap is a slug-keyed DAG (`catalogs/roadmap.json`: 3 open slices — `storage-graduation-sqlite-postgres-duckdb`, `offline-rl-policy-tuning`, and explicitly `deferred` `thin-local-ui-and-edge-bridge` behind machine-readable `activation_triggers`). `select_next_roadmap_slice(Path("."))` ranks `storage-graduation-sqlite-postgres-duckdb` (`later`, advisory scale triggers) ahead of `offline-rl-policy-tuning` (`later`). Immediate next operational step after merge is running `python -m adapters.cli onboard-model --from-warehouse --apply --open-pr` so mprovenAI self-graduates verified cloud models in a dedicated pure-catalog PR.
- `src/mprovenAI/harness/` public facades and focused subpackages: `harness.py` with `loop/`; `runtime_policy.py` with `policy/`; `routing.py` with `routing_engine/`; `gates.py`, `code_checks.py` with `code_check_rules/`, `catalog_hygiene.py` with `catalog_hygiene_checks/` (including `shard_loader.py` and `line_ratchet.py`), `run_gates.py` with `gate_runners/`; `skills.py` with `skill_engine/`; `onboarding.py` with `onboarding_engine/`; plus `validate.py`, `reflect_readme.py`, and `handlers/`.
- Isolated adapter facades (`contracts.py`, `transport.py`, `quota.py`, `budget.py`, `promote.py`, `pipeline.py`, `secrets.py`, `onboarding.py`, `model_check.py`, `eval_sweep.py`, `sandbox.py`, `dogfood.py`, `ingest.py`, `trending_model_scout.py`, `oss_scout.py`, `cli.py`) stay thin behind PEP 562 lazy re-exports in `adapters/__init__.py` with focused subpackages documented in `docs/adapters-reference.md`.
- Live slice inventories live only in `catalogs/roadmap.json` and `catalogs/roadmap_completed/` (canonical key `catalogs/roadmap_completed.json`). Permanent decisions live in their owning domain catalogs (`catalogs/loop_topologies.json`, `catalogs/memory.json`, `catalogs/harnesses.json`, `catalogs/gates/`, and `catalogs/secrets.json`).

## Idea hopper launcher
One-time hopper setup stays outside Git. Create `ledger/hopper_config.json` (the `ledger/` directory is gitignored) with the hopper document id and a path to a Google service-account JSON key that lives outside the repository:

```json
{
  "document_id": "<IDEA_HOPPER_DOC_ID>",
  "service_account_file": "C:\\Users\\<you>\\secrets\\hopper-service-account.json"
}
```

The config stores the document id and the key path. Raw key contents stay in that external JSON file. `IDEA_HOPPER_DOC_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON`, and `GOOGLE_SERVICE_ACCOUNT_FILE` override the file when they are set. Double-click `scripts/run_hopper.cmd` to run `python -m adapters.cli triage --from-gdoc --publish --limit 5` with `.venv\\Scripts\\python.exe`, `PYTHONPATH=src`, and `PYTHONUTF8=1`. The launcher pauses so the summary card stays on screen. When `BW_SESSION` is empty, triage offers the one-line Bitwarden unlock reminder.

## End-user quick-start & Ollama / secret checklist
Full step-by-step instructions live in `docs/architecture.md` ("End-User Setup Walkthrough (Point A to Point B)"). Summary for fresh runs:
1. Activate `.venv` and confirm baseline gates pass (`PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`).
2. Run `python -m adapters.cli doctor [--compute-cloud]` or `python -m adapters.model_check --setup [--secret-backend <adapter_id>]` to probe cataloged local loopback runtimes, discover `/v1/models` tags, inspect redacted secret backends ranked strictly by `catalogs/secrets.json` `preference_rank`, and generate a Draft 2020-12 **Usage snapshot** for cloud-first fallback when local runtimes are absent:
   - Local Ollama running: use `local_ollama_qwen3_8b`, `local_ollama_qwen3_8_27b` (`qwen3.8:27b`), or `local_ollama_qwen3_32b` with zero API keys.
   - Alternate local server running (LM Studio, vLLM, llama.cpp): use `local_openai_compatible_workstation` or `local_vllm_high_throughput`.
   - Cloud or fallback path: pick a provider-ready canonical catalog slot (`cloud_nvidia_nim_nemotron_3_5_super_vl_120b_a12b`, `cloud_groq_openai_gpt_oss_120b`, `cloud_google_gemini_3_5_flash_lite`, `cloud_openrouter_free_router`, `cloud_cohere_command_a_03_2025`, `cloud_zai_glm_4_5_flash`, `cloud_cloudflare_meta_llama_3_3_70b_instruct_fp8_fast`, or template slots) backed by `catalogs/secrets.json` and sharded `catalogs/onboarding_profiles/`.
3. Choose an external secret store outside Git, catalogs, logs, and telemetry (all raw credentials stay behind `SecretValue` and `secret://`):
   - Bitwarden (preferred, `secret://bitwarden/<scope>/<key_name>`): `bw login`, `bw unlock` (export `BW_SESSION`), store item `mprovenAI/<scope>/<key_name>`.
   - OS Keyring (desktop fast path, `secret://os_keyring/<scope>/<key_name>`): `pip install keyring`, `python -m keyring set mprovenAI:<scope> <key_name>`.
   - Ephemeral shell environment (`local_env`, zero-install fast path, `secret://local_env/<scope>/<key_name>`): export `MPROVENAI_SECRET_<SCOPE>_<KEY_NAME>` strictly in your current shell session.
4. Run redacted checks (`python -m adapters.cli doctor --compute-cloud`, `python -m adapters.cli check "<prompt>"`, `python -m adapters.cli onboard-model --from-warehouse`, `python -m adapters.cli build "<task>" --dry-run`) and verify all local gates cleanly ahead of opening a PR.

## Key design decisions for fresh sessions
- Normalized core vs. sharded companion catalogs: `catalogs/models/` stays lean and ML-prepared for core slot identity, routing, and transport attributes, while declarative **Capability labels** live in sharded `catalogs/model_capabilities/` and per-entity onboarding profiles plus modality/access-gate patterns live in sharded `catalogs/onboarding_profiles/`.
- Declarative **Catalog normalization gate** & **Curation cap-ratchet gate**: `catalog_normalization_gate` enforces centralized onboarding separation and foreign-key referential integrity, while `curation_cap_ratchet_gate` locks operational catalog line caps `<= 500`, `complexity_cap.max_file_lines <= 400`, empty grandfathered line-cap maps, and `grandfathered_baseline_count <= 49`.
- Folder-capable catalog loader: `load_catalog_payload` and `iter_catalog_source_files` in `src/mprovenAI/harness/catalog_hygiene_checks/shard_loader.py` load any catalog identically from a single file or deterministically merged sorted `catalogs/<name>/*.json` domain shards.
- Small-model context budget: `package_sprawl_and_doc_budget_gate` caps new subpackages at `<= 15` modules, locks existing flat `*_parts/` directories against growth, and caps `docs/architecture.md` and `HANDOFF.md` paragraphs at `<= 1800` characters, with detailed adapter documentation in `docs/adapters-reference.md`.
- Layered purity intact: `src/mprovenAI/projection/` remains strictly pure and `adapters/` remains isolated outside `src/mprovenAI/` under `module_boundary_check`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified local checks on `feat/canonical-model-slot-naming-overhaul` (branched from `main` `f346208`): fast quiet checks, full quiet checks (`7/7` pass, coverage `>= 80%`, zero shard timeouts), CI canary override `unittest` run (`MPROVENAI_LOCAL_MODEL=canary-local-model`, `MPROVENAI_LOCAL_ENDPOINT=http://localhost:9999/v1`), fresh-subprocess import isolation across `mprovenAI.harness.code_checks`, `mprovenAI.harness.run_gates`, `adapters.cli`, `adapters.onboarding`, and `adapters.quota_engine.drain_planner` confirming zero circular `ImportError` and `"unittest" not in sys.modules`, `python -m adapters.eval_sweep --golden-trajectories --split all` (`11/11` PASS, `Catalogs mutated: False`), `python -m adapters.eval_sweep --gate-ratchet-canaries --split all` (`2/2` promotable, `Catalogs mutated: False`), and `pre-commit run --all-files` (`6/6` PASS).
- Pending remote checks: remote GitHub Actions CI (`gates-and-tests`, including Gitleaks, CI canary overrides, and OIDC Codecov upload) on `feat/canonical-model-slot-naming-overhaul` and human PR review.

## Housekeeping items for the next builder
- Proceed to Overhaul Slice 3 (new model activation such as Gemma 4 and operational self-graduation) once Overhaul Slice 2 merges.
- Keep `thin-local-ui-and-edge-bridge` deferred behind its three `activation_triggers` until explicit human activation sign-off.

## Transition note
A fresh session starts from `main` after `feat/canonical-model-slot-naming-overhaul` (branched from `main` `f346208`, Overhaul Slice 2 of 3) merges, with `canonical_model_slot_naming_gate`, canonical `<scope>_<provider>_<endpoint_model_slug>` model slot IDs, zero-data-loss `legacy_slot_ids` telemetry aliasing, and template/scarce-Wave-2 drain planner protections active. Read `docs/architecture.md`, `docs/adapters-reference.md`, `GLOSSARY.md`, `HANDOFF.md`, `docs/catalogs-and-ingestion.md`, and the authoritative `catalogs/` files first, then run `.\scripts\run_quiet_checks.ps1 -Fast` during iteration and full `.\scripts\run_quiet_checks.ps1` plus `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block to run verified warehouse model self-graduation or the next open slice:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, docs/adapters-reference.md, GLOSSARY.md, HANDOFF.md, docs/catalogs-and-ingestion.md, catalogs/roadmap.json, catalogs/roadmap_completed/ (roadmap_completed.json), catalogs/loop_topologies.json, catalogs/harnesses.json, catalogs/gates/ (gates.json), catalogs/eval_benchmarks/ (eval_benchmarks.json), catalogs/golden_trajectories.json, catalogs/models/ (models.json), catalogs/model_capabilities/ (model_capabilities.json), catalogs/onboarding_profiles/ (onboarding_profiles.json), catalogs/skills/ (skills.json), catalogs/roles.json, catalogs/output_formats.json, catalogs/input_formats.json, catalogs/templates.json, catalogs/memory.json, catalogs/resilience.json, catalogs/secrets.json, and catalogs/principles.json first.
Mission: autonomous, multi-model software design and self-improvement for non-technical users. Local GPU models and cloud models draft and cross-check one another inside deterministic gates.
Core code lives in src/mprovenAI/ (harness/ facades plus subpackages loop/, policy/, routing_engine/, gate_runners/, catalog_hygiene_checks/, code_check_rules/, skill_engine/, onboarding_engine/, plus pure projection/) with isolated adapters/ facades behind PEP 562 lazy re-exports in adapters/__init__.py (documented in docs/adapters-reference.md).
Active preventive gates: complexity_cap (McCabe <= 10, max_file_lines <= 400; new/touched <= 350), catalog_onboarding_and_retention_gate (unconditional per-shard line caps), curation_cap_ratchet_gate (locks operational catalog ceilings <= 500, module caps <= 400, empty grandfathered maps, static-knob baseline <= 49), uncataloged_policy_cap_gate (Static-Knob Ratchet across resilience, eval_benchmarks, routers, harnesses, loop_topologies, onboarding_profiles), anti_hardcoding_gate (blocks hardcoded live model names and adapter brand literals), and package_sprawl_and_doc_budget_gate (max 15 modules per new package + <= 1800-char doc paragraphs).
Immediate next step: run python -m adapters.cli onboard-model --from-warehouse --apply --open-pr to self-graduate verified, live-available models in a dedicated pure-catalog PR. Keep thin-local-ui-and-edge-bridge deferred behind its three activation_triggers.
Activate .venv and run .\scripts\run_quiet_checks.ps1 (supporting -Fast, -Serial, -Workers, -ShardTimeout) and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
