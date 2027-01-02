# Handoff

## Current repository state
- Latest merged `main` commit: PR #261 (`96e8085`, Clean-State Phase 2 / PR C2 promoting `adapters/drain/` to Layer 6, retiring `adapters/quota_engine/drain/`, cutting low-layer upward edges, and shrinking the Tarjan SCC cycle from 19 to 8 members) following PR #259 (`5f8b710`, refreshed sanitized `docs/public_snapshot.json` and `README.md`), PR #258 (Clean-State Phase 1 / PR C1 `1,000`-line God-file backstop), PR #256 (`0950b2a`, PR H3 **AST repo map** and **Symbol-scoped context slicing**), PR #252 (`7523506`, PR H2 `function_length_ratchet_gate` and `adapter_layer_dag_gate`), and PR #249 (`1338e4a`, PR H1 `adapter_runtime_invariants_gate` and typed `DrainOutcome`).
- Active feature branch: `refactor/consolidate-eval-and-model-check-packages` (branched from clean `origin/main` `96e8085`), delivering Clean-State Phase 3 (PR C3):
  - Raised `package_sprawl_and_doc_budget_gate` to a `25`-module junk-drawer backstop (`DEFAULT_MAX_MODULES_PER_PACKAGE = 25`), trimming `grandfathered_package_module_caps` from 7 entries down to 2 (`adapters/onboarding_parts: 33`, `adapters/quota_parts: 27`).
  - Consolidated `adapters/model_check_parts/` from 29 flat files down to 19 cohesive modules (`<= 900` lines each) and retired `model_lineage.py` in favor of Layer 0 `adapters/contract_parts/lineage.py`.
  - Reorganized `adapters/eval_parts/` from 62 flat files plus 2 `faults/` modules (64 total) into 6 nested bounded subpackages (`benchmarks/` [5], `canaries/` [6], `scheduling/` [10], `execution/` [8], `faults/` [6], `scoring/` [10]) plus top-level `cli.py` and PEP 562 lazy `__init__.py` (46 total non-init modules), retiring `modality_metadata.py` in favor of Layer 0 `adapters/contract_parts/modality_metadata.py`.
  - Eliminated the Layer 3 -> Layer 4 `model_check_parts -> eval_parts` upward edge by moving pure `estimate_vram_eviction_penalty_ms` down into Layer 3 `adapters/model_check_parts/routing.py` (imported downward by Layer 4 `adapters/eval_parts/scoring/checker_scoring.py`), promoted 26 unlocked `# noqa: PLC0415` lazy imports to top-level imports, and ratcheted `catalogs/gates/05_architecture_ratchets.json` strictly downward: `legacy_allowed_edges` `7 -> 6` pairs (`21 -> 12` file-edges), `max_plc0415_count` `61 -> 35`, and `grandfathered_baseline_count` `119 -> 117`.
  - Updated `distinct_model_family_gate` wiring target (`routing.py`), expanded `__all__` reflection and PR C3 regression tests in `tests/test_architecture_layer_dag_and_function_ratchet.py`, and synced `docs/adapters-reference.md`, `docs/architecture.md`, `GLOSSARY.md`, `README.md`, and `HANDOFF.md`.
- `catalog_onboarding_and_retention_gate` enforces unconditional per-shard `max_recommended_lines` caps with `split_candidates=[]` across `catalogs/gates/` (5 shards, 63 gates, 52 active), `catalogs/tools/`, `catalogs/models/`, `catalogs/model_capabilities/`, `catalogs/onboarding_profiles/`, `catalogs/skills/`, `catalogs/eval_benchmarks/`, and `catalogs/roadmap_completed/`.
- Forward roadmap (`catalogs/roadmap.json`): 3 open slices (`storage-graduation-sqlite-postgres-duckdb`, `offline-rl-policy-tuning`, and explicitly `deferred` `thin-local-ui-and-edge-bridge` behind machine-readable `activation_triggers`). Next milestones:
  - Live feature work (`SYS-002`) alongside optional `tests/` cleanup or follow-on consolidation of `adapters/onboarding_parts/` (33) and `adapters/quota_parts/` (27) to shrink the remaining 8-member Layer 3–5 cycle downward.
- Live slice inventories live only in `catalogs/roadmap.json` and `catalogs/roadmap_completed/`. Permanent architectural decisions live in their owning domain catalogs (`catalogs/loop_topologies.json`, `catalogs/memory.json`, `catalogs/harnesses.json`, `catalogs/gates/`, and `catalogs/secrets.json`).

## Idea hopper launcher
One-time hopper setup stays outside Git. Create `ledger/hopper_config.json` (gitignored) with the hopper document id and a path to an external Google service-account JSON key:

```json
{
  "document_id": "<IDEA_HOPPER_DOC_ID>",
  "service_account_file": "C:\\Users\\<you>\\secrets\\hopper-service-account.json"
}
```

`IDEA_HOPPER_DOC_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON`, and `GOOGLE_SERVICE_ACCOUNT_FILE` override the file when set. Double-click `scripts/run_hopper.cmd` to run `python -m adapters.cli triage --from-gdoc --publish --limit 5`.

## End-user quick-start & Ollama / secret checklist
Full step-by-step instructions live in `docs/architecture.md` ("End-User Setup Walkthrough (Point A to Point B)"). Summary for fresh runs:
1. Activate `.venv` and confirm baseline gates pass (`PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`).
2. Run `python -m adapters.cli doctor [--compute-cloud] [--quota]` or `python -m adapters.model_check --setup [--secret-backend <adapter_id>]` to probe local runtimes, inspect ranked secret backends from `catalogs/secrets.json`, and generate a schema-valid **Usage snapshot**:
   - Local Ollama: `local_ollama_qwen3_8b`, `local_ollama_qwen3_8_27b`, or `local_ollama_qwen3_32b` with zero API keys.
   - Alternate local server (LM Studio, vLLM, llama.cpp): `local_openai_compatible_workstation` or `local_vllm_high_throughput`.
   - Cloud or fallback path: provider-ready canonical slots across NVIDIA NIM, Groq, Google Gemini, OpenRouter, Mistral, SambaNova, Cohere, Z.ai GLM, and Cloudflare Workers AI.
3. Choose an external secret store outside Git (`bitwarden` preferred rank 1, `os_keyring` rank 2, or ephemeral `local_env` rank 3) behind `SecretValue` and `secret://` URIs.
4. Verify locally with `python -m adapters.runtime_invariants`, `python -m adapters.eval_sweep --golden-trajectories --split all`, and `.\scripts\run_quiet_checks.ps1`.

## Key design decisions for fresh sessions
- Enterprise code-quality philosophy: `complexity_cap` enforces McCabe `<= 10` plus an unconditional `1,000`-line God-file backstop (`max_file_lines = 1000`, aligned with pylint C0302 / SonarQube), `function_length_ratchet_gate` caps new functions at `<= 60` lines, `adapter_layer_dag_gate` locks one-way `adapters/` layers (`0..7`), Tarjan SCC cycles, and `# noqa: PLC0415` counts, `adapter_runtime_invariants_gate` verifies 5 offline contracts in `< 2s`, and pure-stdlib **AST repo map** / **Symbol-scoped context slicing** serve small models cleanly without artificial file-squeezing.
- Normalized core vs. sharded companion catalogs: `catalogs/models/` stays lean and ML-prepared while **Capability labels** live in `catalogs/model_capabilities/` and onboarding profiles plus modality patterns live in `catalogs/onboarding_profiles/`.
- Declarative **Catalog normalization gate** & **Curation cap-ratchet gate**: `catalog_normalization_gate` enforces centralized onboarding separation and foreign-key integrity, while `curation_cap_ratchet_gate` locks operational JSON catalog shard caps `<= 500`, `complexity_cap.max_file_lines <= 1000`, empty grandfathered line-cap maps, and `grandfathered_baseline_count <= 49`.
- Folder-capable catalog loader: `load_catalog_payload` and `iter_catalog_source_files` (`shard_loader.py`) load single-file and domain-sharded `catalogs/<name>/*.json` catalogs identically.
- Small-model context budget: `package_sprawl_and_doc_budget_gate` enforces a `<= 25`-module per-package junk-drawer backstop (with only `adapters/onboarding_parts` at 33 and `adapters/quota_parts` at 27 grandfathered) and caps `docs/architecture.md` and `HANDOFF.md` paragraphs at `<= 1800` chars, with table-driven adapter docs in `docs/adapters-reference.md`.
- Layered purity intact: `src/mprovenAI/projection/` stays strictly pure and `adapters/` stays isolated outside `src/mprovenAI/` under `module_boundary_check`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified local checks on `refactor/consolidate-eval-and-model-check-packages` (branched from `origin/main` `96e8085`): `.\scripts\run_quiet_checks.ps1 -Fast`, full `.\scripts\run_quiet_checks.ps1` (`7/7` pass, coverage `>= 80%`), CI canary override `unittest` sweep (`MPROVENAI_LOCAL_MODEL=canary-local-model`, `MPROVENAI_LOCAL_ENDPOINT=http://localhost:9999/v1`), `python -m adapters.eval_sweep --golden-trajectories --split all` (`11/11` pass, `Catalogs mutated: False`), `python -m adapters.runtime_invariants` (`5/5` pass, `< 2000ms`), and `pre-commit run --all-files`.
- Pending remote checks: remote GitHub Actions CI (`gates-and-tests`, including Gitleaks, CI canary overrides, and OIDC Codecov upload) on `refactor/consolidate-eval-and-model-check-packages` and human adversarial PR review.

## Housekeeping items for the next builder
- Advance to the next live feature milestone (`SYS-002`) or optional `tests/` cleanup, plus optional follow-on consolidation of the last two grandfathered directories (`adapters/onboarding_parts` at 33, `adapters/quota_parts` at 27) and the remaining 8-member Layer 3–5 cycle in `adapter_layer_dag_gate`.
- Keep `thin-local-ui-and-edge-bridge` deferred behind its three `activation_triggers` until explicit human activation sign-off.

## Transition note
A fresh session starts from `main` after PR C3 (`refactor/consolidate-eval-and-model-check-packages`, branched from `origin/main` `96e8085`) merges, raising the package-sprawl cap to `25` (trimming `grandfathered_package_module_caps` `7 -> 2`), consolidating `adapters/model_check_parts/` (`29 -> 19` modules), organizing `adapters/eval_parts/` (`64 -> 46` modules across 6 nested bounded subpackages plus top-level `cli.py`), retiring `modality_metadata.py` and `model_lineage.py` shims, removing the `model_check_parts -> eval_parts` upward edge (`7 -> 6` pairs, `21 -> 12` file-edges), and lowering `# noqa: PLC0415` (`61 -> 35`) and `grandfathered_baseline_count` (`119 -> 117`). Next milestone is `SYS-002` (or optional `tests/` cleanup). Read `docs/architecture.md`, `docs/adapters-reference.md`, `GLOSSARY.md`, `HANDOFF.md`, `docs/catalogs-and-ingestion.md`, and the authoritative `catalogs/` files first, then run `.\scripts\run_quiet_checks.ps1 -Fast` during iteration and full `.\scripts\run_quiet_checks.ps1` plus `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block to implement `SYS-002`, optional `tests/` cleanup, or the next open slice:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, docs/adapters-reference.md, GLOSSARY.md, HANDOFF.md, docs/catalogs-and-ingestion.md, catalogs/roadmap.json, catalogs/roadmap_completed/ (roadmap_completed.json), catalogs/loop_topologies.json, catalogs/harnesses.json, catalogs/gates/ (gates.json), catalogs/eval_benchmarks/ (eval_benchmarks.json), catalogs/golden_trajectories.json, catalogs/models/ (models.json), catalogs/model_capabilities/ (model_capabilities.json), catalogs/onboarding_profiles/ (onboarding_profiles.json), catalogs/skills/ (skills.json), catalogs/roles.json, catalogs/output_formats.json, catalogs/input_formats.json, catalogs/templates.json, catalogs/memory.json, catalogs/resilience.json, catalogs/secrets.json, and catalogs/principles.json first.
Mission: autonomous, multi-model software design and self-improvement for non-technical users. Local GPU models and cloud models draft and cross-check one another inside deterministic gates.
Core code lives in src/mprovenAI/ (harness/ facades plus subpackages loop/, policy/, routing_engine/, gate_runners/, catalog_hygiene_checks/, code_check_rules/, architecture_checks/, skill_engine/, onboarding_engine/, plus pure projection/) with isolated adapters/ facades behind PEP 562 lazy re-exports in adapters/__init__.py (documented in docs/adapters-reference.md).
Active preventive gates: complexity_cap (McCabe <= 10, max_file_lines <= 1000 God-file backstop), function_length_ratchet_gate (max_function_lines <= 60 non-increasing ratchet, baseline <= 117), adapter_layer_dag_gate (one-way adapters/ layer DAG 0..7, legacy_allowed_edges <= 6 pairs / 12 file-edges, Tarjan SCC cycle ceiling <= 8 members, and PLC0415 ratchet <= 35), adapter_runtime_invariants_gate (5 offline behavioral invariants), catalog_onboarding_and_retention_gate (unconditional per-shard line caps <= 500), curation_cap_ratchet_gate (locks operational catalog ceilings <= 500, module caps <= 1000, empty grandfathered maps, static-knob baseline <= 49), uncataloged_policy_cap_gate (Static-Knob Ratchet across resilience, eval_benchmarks, routers, harnesses, loop_topologies, onboarding_profiles), anti_hardcoding_gate (blocks hardcoded live model names and adapter brand literals), and package_sprawl_and_doc_budget_gate (25-module junk-drawer backstop with only onboarding_parts and quota_parts grandfathered + <= 1800-char doc paragraphs).
Next milestone: SYS-002 (or optional tests/ cleanup and further Layer 3-5 cycle shrinkage after PR C3 consolidation of eval_parts/ and model_check_parts/). Keep thin-local-ui-and-edge-bridge deferred behind its three activation_triggers.
Activate .venv and run .\scripts\run_quiet_checks.ps1 (supporting -Fast, -Serial, -Workers, -ShardTimeout) and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
