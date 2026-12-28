# Catalog Guide and Entry Ingestion Procedure

This guide documents the **Catalog registry** layout in `catalogs/` and the repeatable `"planned"`-first workflow for ingesting new entries into `markprovenzano/mprovenAI` while keeping schemas, **Deterministic gates**, and source-of-truth files synchronized.

---

## Grouped Catalog Map

`mprovenAI` organizes all 24 strict Draft 2020-12 JSON catalogs under `catalogs/` into six functional groups, governed by `catalogs/meta.json` and protected by **Catalog retention class** tiers (`protected_core`, `long_term_foundation`, `curated_operational`, `ephemeral_staging`):

| Group | Catalogs | Primary Role |
| :--- | :--- | :--- |
| **Models, Capabilities & Routing** | `models/` (`models.json`), `model_capabilities.json`, `routers.json` | Defines provider-agnostic model slots (sharded into three domain files under `catalogs/models/*.json`), normalized **Capability labels** (`runtime_class`, `provider_family`, `workflow_roles`, `strengths`, `speed_tier`, `cost_profile`), and routing/fallback/delegation policies. |
| **Harness Profiles & Loop Topologies** | `harnesses.json`, `loop_topologies.json` | Defines selectable **Harness** profiles and the **Loop topology catalog** (`default_loop_topology_id` bindings, execution stages, and adaptive defaults) verified by `harness_topology_parity_check`. |
| **Onboarding, Secrets & Profiles** | `onboarding_presets.json`, `onboarding_profiles.json`, `secrets.json` | Provides plain-English onboarding presets, centralized per-entity onboarding profiles keyed by `(entity_catalog, entity_id)` with a 700-line `max_recommended_lines` bound in `catalogs/meta.json`, and external credential-store adapters (`secret://` URIs with zero raw secrets in Git). |
| **Skills, Tools, Roles & Formats** | `skills/` (`skills.json`), `tools/` (`tools.json`), `roles.json`, `principles.json`, `input_formats.json`, `output_formats.json` | Defines **Core skills** and scoped **Skills** (sharded into three domain files under `catalogs/skills/*.json`: `01_core_skills.json` for the 4 universal `is_core: true` invariants, `02_scoped_skills.json` for selectively scoped `is_core: false` skills including **Check selection policy**, and `99_planned_candidates.json` for ingested `"planned"` starter skills carrying optional `domain_tags`), deterministic/security tools (sharded into five domain files under `catalogs/tools/*.json`), agent roles (including optional provisional `delegation_tier`, `default_input_format_id`, `default_output_format_id`, `default_skills`, and `allowed_tool_categories` join fields), system principles, projection slice profiles (including active diff-focused `artifact_diff_slice`), and structured output schemas (including active inter-role `audit_verdict`, `execution_plan`, and `session_kickoff_card`). |
| **Gates, Resilience & Failures** | `gates/` (`gates.json`), `resilience.json`, `failures.json` | Configures active and planned **Deterministic gates** (sharded into four domain files under `catalogs/gates/*.json`, including `catalog_normalization_gate`, `catalog_onboarding_and_retention_gate` with unconditional per-shard line caps, `roadmap_archiving_gate`, `model_activation_gate`, and `runtime_secret_redaction_gate`), fallback/pacing rules, and failure safeguards. |
| **State, Telemetry, Roadmap & Meta** | `memory.json`, `telemetry.json`, `roadmap.json`, `roadmap_completed.json`, `templates.json`, `file_relationships.json`, `meta.json` | Tracks external **Ledger**, roadblock queue, and zero-Docker local memory scopes (`ephemeral_run_scratchpad`, `artifact_pointer_store`, `local_markdown_knowledge`), telemetry exporters, active/planned/deferred roadmap slices, archived completed slices, repository templates and active modular prompt-assembly blocks (`role_preamble_block`, `skill_contract_block`, `audit_verdict_envelope_block`, `session_kickoff_brief_block`), file relationships, and catalog metadata. |

---

## Core Catalog Rules

*   **Declarative single source of truth:** Keep model choices, router rules, loop topologies, gate definitions, and onboarding presets in `catalogs/` (single `catalogs/<name>.json` files or sorted domain-shard folders `catalogs/<name>/*.json` loaded transparently through `load_catalog_payload` and `iter_catalog_source_files`) rather than hardcoding selections in core Python modules (`src/mprovenAI/`).
*   **Domain-folder sharding and unconditional line caps:** `catalogs/gates/` (4 shards, canonical key `gates.json`), `catalogs/tools/` (5 shards, canonical key `tools.json`), `catalogs/models/` (3 shards, canonical key `models.json`), and `catalogs/skills/` (3 shards: `01_core_skills.json`, `02_scoped_skills.json`, and `99_planned_candidates.json`, canonical key `skills.json`) are actively partitioned into domain folders well below `max_recommended_lines`, with `split_candidates` empty (`[]`). Future catalogs approaching `max_recommended_lines` follow the same lexicographically ordered folder layout.
*   **Lean universal core skills:** Retain `is_core: true` strictly for the four universal invariants in `catalogs/skills/01_core_skills.json` (`compact-handoff`, `one-primary-output`, `positive-framing`, `scope-to-projected-slice`); stage all newly ingested and domain/step-specific skills with `is_core: false`, `status: "planned"`, and explicit `applies_to_harnesses` and `steps` scoping.
*   **Stage new entries as `"planned"` first:** Introduce candidate entries in `"planned"` status and validate them before promoting to `"active"` or changing live runtime defaults.
*   **Normalized companion records:** Keep inline onboarding and capability fields out of `catalogs/models.json` and `catalogs/secrets.json`; place **Capability labels** in `catalogs/model_capabilities.json` and per-entity setup metadata in `catalogs/onboarding_profiles.json` so `catalog_normalization_gate` passes. Compact warehouse companion writes stay inside the `onboarding_profiles.json` 700-line curation bound recorded in `catalogs/meta.json`.
*   **External secret isolation:** Reference credentials strictly via `secret://<adapter_id>/<scope>/<key_name>` and keep raw API keys, tokens, and personal data outside Git, catalogs, logs, and telemetry.
*   **Affirmative positive framing:** Write catalog descriptions, notes, and documentation using clear, affirmative guidance that satisfies `negative_framing_detector`, `stateful_drift_detector`, and `domain_term_check`.

---

## Catalog Entry Ingestion Procedure

1.  **Select the target catalog and check overlap:** Match the candidate entry to its primary catalog in `catalogs/meta.json` (and companion catalogs such as `model_capabilities.json` or `onboarding_profiles.json` when applicable) and confirm no duplicate ID or overlapping entry already covers the need.
2.  **Run the modular source-agnostic ingestion pipeline (`adapters/ingest.py`):**
    *   Submit candidate JSON batches from any pluggable source (`notebooklm`, `gemini`, `manual`, or future UI uploads) across `skills`, `roles`, `tools`, and `models` via:
        `PYTHONPATH=src PYTHONUTF8=1 python -m adapters.ingest --input <batch.json> [--source notebooklm|gemini|manual] [--near-duplicate-threshold 0.82] [--apply] [--json]`
    *   Refresh the live ingestion contract (required fields, enums, envelope, affirmative framing rules, and existing IDs) with:
        `PYTHONPATH=src PYTHONUTF8=1 python -m adapters.ingest --export-contract`
        which writes `docs/INGESTION_CONTRACT.md`. The same verbs are available from `python -m adapters.cli ingest`.
    *   **Pre-schema sanitization (`adapters/ingest_parts/sanitizer.py`):** Runs `scan_untrusted_output` (prompt-injection and NFKC/bidi/zero-width Unicode detection), secret/PII scanning and `redact_payload_values(..., redact_pii=True)`, affirmative positive-framing and stateless-drift checks, and enforces `"status": "planned"` plus `"is_core": false` on newly ingested skills.
    *   **Deterministic duplicate and near-duplicate gate (`adapters/ingest_parts/dedup.py`):** Blocks exact ID matches, exact normalized title/name matches, and high-similarity near-duplicates (`>= 0.82` default combining `difflib.SequenceMatcher` and normalized token Jaccard overlap across catalog and within-batch peers) with clear match provenance, while attaching non-blocking `similarity_warnings` for moderate overlap (`>= 0.65`).
    *   **Strict Draft 2020-12 batch validation, companion synthesis, and safe staging (`adapters/ingest_parts/pipeline.py`, `companions.py`, `companion_synth.py`, `writer.py`, `cli.py`):** Delegates schema and cross-catalog checks to `validate_catalog_entry_onboarding_batch`, defaults to safe dry-run (`catalogs_mutated: false`) reporting `planned_companions` alongside a concise plain-English summary card (or redacted JSON via `--json`), and persists accepted `"planned"` entries atomically into `catalogs/<entity>/99_planned_candidates.json` (for sharded catalogs) or single-file catalogs plus missing companion entries into `catalogs/model_capabilities.json` and `catalogs/onboarding_profiles.json` strictly when `--apply` is passed with zero blocking errors.
3.  **Draft preset-backed entries when preferred:** For guided single or batch preset drafting, use `draft_planned_candidate_batch` or `render_onboarding_record_from_preset` / `validate_guided_onboarding_submission` with `"status": "planned"`, strict `additionalProperties: false` compliance, and zero embedded secrets or negative framing.
4.  **Verify foreign keys and normalization:** Confirm every foreign key (such as `model_id` in `model_capabilities.json` or `(entity_catalog, entity_id)` and `secret://<adapter>/` prefixes in `onboarding_profiles.json`) resolves cleanly and no disallowed inline fields remain in entity catalogs.
5.  **Run deterministic gates and unit tests:** Run `PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates`, `PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v`, and `pre-commit run --all-files` inside `.venv` before opening or merging a PR.
6.  **Synchronize source-of-truth docs when needed:** Add any new bolded domain term to `GLOSSARY.md` in the same change, and update `docs/architecture.md`, `catalogs/roadmap.json`, `catalogs/roadmap_completed.json`, and `HANDOFF.md` whenever slice status, architecture behavior, or handoff state changes.

---

## Harness Handoff Split (Grok & Antigravity)

*   **Repo PR & roadmap scope:** Capture catalog maps, ingestion rules, roadmap slice sequencing, and explicit delegation notes in Git/catalogs/docs so every session starts from a single source of truth.
*   **Grok & Antigravity follow-up scope:** Delegate multi-file code edits, local `.venv` gate/test/coverage runs, live endpoint checks (`Ollama`, `NVIDIA NIM`, `Groq`), and interactive UI/workflow execution to your local Grok or Antigravity harness runs when quota and runtime environments are available.
