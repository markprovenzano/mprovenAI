# Handoff

## Current repository state
- Latest merged `main` commit: PR #257 (`460e6e5`, refreshed sanitized `docs/public_snapshot.json` and `README.md`) following PR #256 (`0950b2a`, PR H3 pure-stdlib **AST repo map**, **Symbol-scoped context slicing**, and Issues #253/#255), PR #254 (`b342272`), PR #252 (`7523506`, PR H2 `function_length_ratchet_gate` and `adapter_layer_dag_gate`), PR #249 (`1338e4a`, PR H1 `adapter_runtime_invariants_gate` and typed `DrainOutcome` `StrEnum`), and PR #204 (`7da409b`, Single Quota Authority).
- Active feature branch: `docs/human-readable-architecture-and-complexity-policy` (branched from clean `origin/main` `460e6e5`), delivering Clean-State Phase 1 (PR C1):
  - Adopted the industry-standard `1,000`-line Python God-file backstop (`complexity_cap.max_file_lines = 1000` in `catalogs/gates/02_security_and_boundaries.json`, `DEFAULT_MAX_FILE_LINES = 1000` with catalog-aware default lookup in `src/mprovenAI/harness/code_check_rules/complexity_and_security.py`, and `max_file_lines_ceiling = 1000` in `catalogs/gates/03_catalog_and_roadmap_hygiene.json` and `curation_cap_ratchet.py`), keeping McCabe complexity `<= 10`, `function_length_ratchet_gate` `<= 60` lines on new functions, and ALL operational JSON catalog shard ceilings locked at `<= 500` lines with empty grandfathered maps and `split_candidates=[]`.
  - Retired 18 legacy test files' duplicate hardcoded per-file line-count magic-number assertions (`<= 400`, `380`, `340`, `300`, `260`, `250`, `200`) onto catalog-driven `module_size_cap_check(..., base_dir=Path("."))` + `complexity_cap_check(...)`, and updated `tests/test_module_size_ratchet.py` (including a zero-duplicate-magic-cap regression guard) and `tests/test_arch_sharding_preventive_gates_and_check_stability.py` to enforce the authoritative `1,000`-line backstop cleanly.
  - Overhauled `README.md` into a 60-second senior-engineer walkthrough with a 3-layer Mermaid architecture diagram, a 30-second zero-API-key verification quickstart (`run_gates`, `adapters.runtime_invariants`, `eval_sweep --golden-trajectories`), a radically honest Active Architectural Ratchets section pointing to `catalogs/gates/05_architecture_ratchets.json`, and synced `<!-- BEGIN_REFLECT_STATUS -->` markers verified via `reflect_readme`.
  - Rewrote `docs/adapters-reference.md` into crisp Layer `0..7` Markdown tables with short subsystem notes (`<= 400` chars per prose paragraph, replacing the prior 3,831-char run-on bullet) and tightened `docs/architecture.md` top-to-bottom with an explicit enterprise code-quality philosophy section well inside `package_sprawl_and_doc_budget_gate`.
- `catalog_onboarding_and_retention_gate` enforces unconditional per-shard `max_recommended_lines` caps with `split_candidates=[]` across `catalogs/gates/` (5 shards, 63 gates, 52 active), `catalogs/tools/`, `catalogs/models/`, `catalogs/model_capabilities/`, `catalogs/onboarding_profiles/`, `catalogs/skills/`, `catalogs/eval_benchmarks/`, and `catalogs/roadmap_completed/`.
- Forward roadmap (`catalogs/roadmap.json`): 3 open slices (`storage-graduation-sqlite-postgres-duckdb`, `offline-rl-policy-tuning`, and explicitly `deferred` `thin-local-ui-and-edge-bridge` behind machine-readable `activation_triggers`). Clean-State follow-on refactors ahead of live feature work:
  - PR C2: promote `adapters/quota_engine/drain/` to Layer 6 and break the legacy 19-package cycle in `adapter_layer_dag_gate` (`catalogs/gates/05_architecture_ratchets.json`).
  - PR C3: consolidate flat `adapters/eval_parts/` and `adapters/model_check_parts/` into nested bounded subpackages (`<= 15` modules per package under `package_sprawl_and_doc_budget_gate`).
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
- Small-model context budget: `package_sprawl_and_doc_budget_gate` caps new subpackages at `<= 15` modules, locks flat `*_parts/` directories against growth, and caps `docs/architecture.md` and `HANDOFF.md` paragraphs at `<= 1800` chars, with table-driven adapter docs in `docs/adapters-reference.md`.
- Layered purity intact: `src/mprovenAI/projection/` stays strictly pure and `adapters/` stays isolated outside `src/mprovenAI/` under `module_boundary_check`.

## Local virtual environment setup
Create or refresh the project-local virtual environment ahead of running local checks:
- Windows PowerShell: `python -m venv .venv`, `.venv\Scripts\python.exe -m pip install -e . --group dev`, then set `$env:PYTHONUTF8 = "1"` and `$env:PYTHONPATH = "src"`.
- POSIX shells: `python3 -m venv .venv && .venv/bin/pip install -e . --group dev`, then activate `.venv/bin/activate` with `PYTHONUTF8=1 PYTHONPATH=src`.

## Pre-commit symptom-response rule
Whenever pre-commit fails, capture the exact failing hook ID and rule output from `pre-commit run --all-files` and fix every reported hook issue ahead of pushing. Base fixes directly on the captured hook output rather than guessing from the workflow name alone.

## Checks
- Verified local checks on `docs/human-readable-architecture-and-complexity-policy` (branched from `origin/main` `460e6e5`): `python -m mprovenAI.harness.reflect_readme`, `.\scripts\run_quiet_checks.ps1 -Fast`, full `.\scripts\run_quiet_checks.ps1` (`7/7` pass, coverage `>= 80%`), CI canary override `unittest` sweep (`MPROVENAI_LOCAL_MODEL=canary-local-model`, `MPROVENAI_LOCAL_ENDPOINT=http://localhost:9999/v1`), `python -m adapters.eval_sweep --golden-trajectories --split all` (`11/11` pass, `Catalogs mutated: False`), `python -m adapters.runtime_invariants` (`5/5` pass, `< 2000ms`), and `pre-commit run --all-files`.
- Pending remote checks: remote GitHub Actions CI (`gates-and-tests`, including Gitleaks, CI canary overrides, and OIDC Codecov upload) on `docs/human-readable-architecture-and-complexity-policy` and human adversarial PR review.

## Housekeeping items for the next builder
- Execute Clean-State PR C2: promote `adapters/quota_engine/drain/` from Layer 2 to Layer 6 and break the legacy 19-package cycle tracked in `adapter_layer_dag_gate` (`catalogs/gates/05_architecture_ratchets.json`), ratcheting `legacy_allowed_edges`, `max_cycle_components`, and `legacy_allowed_cycle_members` strictly downward.
- Execute Clean-State PR C3: consolidate flat `adapters/eval_parts/` (62 modules) and `adapters/model_check_parts/` (29 modules) into cohesive nested bounded subpackages (`<= 15` modules per package) leveraging the `1,000`-line God-file backstop.
- Keep `thin-local-ui-and-edge-bridge` deferred behind its three `activation_triggers` until explicit human activation sign-off.

## Transition note
A fresh session starts from `main` after PR C1 (`docs/human-readable-architecture-and-complexity-policy`, branched from `origin/main` `460e6e5`) merges, delivering the `1,000`-line God-file backstop, retirement of 18 duplicate legacy file-line test magic numbers, the 60-second human-first `README.md`, table-driven `docs/adapters-reference.md`, and tightened `docs/architecture.md`. Next clean-state phases are PR C2 (promote `drain/` to Layer 6 and break the 19-package adapter cycle) and PR C3 (consolidate `eval_parts/` and `model_check_parts/` into nested bounded subpackages). Read `docs/architecture.md`, `docs/adapters-reference.md`, `GLOSSARY.md`, `HANDOFF.md`, `docs/catalogs-and-ingestion.md`, and the authoritative `catalogs/` files first, then run `.\scripts\run_quiet_checks.ps1 -Fast` during iteration and full `.\scripts\run_quiet_checks.ps1` plus `pre-commit run --all-files` ahead of opening a PR.

## Fresh-session starter
Start a new conversation with this block to implement Clean-State PR C2 or the next open slice:

```
Repository: markprovenzano/mprovenAI
Read docs/architecture.md, docs/adapters-reference.md, GLOSSARY.md, HANDOFF.md, docs/catalogs-and-ingestion.md, catalogs/roadmap.json, catalogs/roadmap_completed/ (roadmap_completed.json), catalogs/loop_topologies.json, catalogs/harnesses.json, catalogs/gates/ (gates.json), catalogs/eval_benchmarks/ (eval_benchmarks.json), catalogs/golden_trajectories.json, catalogs/models/ (models.json), catalogs/model_capabilities/ (model_capabilities.json), catalogs/onboarding_profiles/ (onboarding_profiles.json), catalogs/skills/ (skills.json), catalogs/roles.json, catalogs/output_formats.json, catalogs/input_formats.json, catalogs/templates.json, catalogs/memory.json, catalogs/resilience.json, catalogs/secrets.json, and catalogs/principles.json first.
Mission: autonomous, multi-model software design and self-improvement for non-technical users. Local GPU models and cloud models draft and cross-check one another inside deterministic gates.
Core code lives in src/mprovenAI/ (harness/ facades plus subpackages loop/, policy/, routing_engine/, gate_runners/, catalog_hygiene_checks/, code_check_rules/, architecture_checks/, skill_engine/, onboarding_engine/, plus pure projection/) with isolated adapters/ facades behind PEP 562 lazy re-exports in adapters/__init__.py (documented in docs/adapters-reference.md).
Active preventive gates: complexity_cap (McCabe <= 10, max_file_lines <= 1000 God-file backstop), function_length_ratchet_gate (max_function_lines <= 60 non-increasing ratchet), adapter_layer_dag_gate (one-way adapters/ layer DAG 0..7, Tarjan SCC cycle ceiling, and PLC0415 ratchet), adapter_runtime_invariants_gate (5 offline behavioral invariants), catalog_onboarding_and_retention_gate (unconditional per-shard line caps <= 500), curation_cap_ratchet_gate (locks operational catalog ceilings <= 500, module caps <= 1000, empty grandfathered maps, static-knob baseline <= 49), uncataloged_policy_cap_gate (Static-Knob Ratchet across resilience, eval_benchmarks, routers, harnesses, loop_topologies, onboarding_profiles), anti_hardcoding_gate (blocks hardcoded live model names and adapter brand literals), and package_sprawl_and_doc_budget_gate (max 15 modules per new package + <= 1800-char doc paragraphs).
Next clean-state milestones: PR C2 (promote adapters/quota_engine/drain/ to Layer 6 and break the 19-package cycle in adapter_layer_dag_gate) followed by PR C3 (consolidate eval_parts/ and model_check_parts/ into nested bounded subpackages). Keep thin-local-ui-and-edge-bridge deferred behind its three activation_triggers.
Activate .venv and run .\scripts\run_quiet_checks.ps1 (supporting -Fast, -Serial, -Workers, -ShardTimeout) and pre-commit run --all-files ahead of opening a PR.
Use positive framing. Update docs/architecture.md, catalogs/, and GLOSSARY.md in the same change as any new domain term or workspace file.
A fresh builder session continues from the latest commit on disk.
```
