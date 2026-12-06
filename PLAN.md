# mprovenAI Plan

Single source of truth for what we build and in what order. Files and directories are created only when a milestone requires them. The **GLOSSARY.md** must be updated in the same commit whenever a new term is introduced or an existing term changes. Architecture changes must be reflected here (or in the successor source of truth) in the same PR.

Every layer (deterministic gates, models, humans) is assumed fallible. The system must contain mechanisms that actively look for disagreement rather than assume agreement. The system is multi-user and agnostic from the start: personal settings belong only to the user who owns them. Selections (output format, model, harness, skill, coordination layer, etc.) are drawn from granular JSON catalogs under `catalogs/` (replacing the early **Choice catalog**). Deterministic rules decide first; when the rules leave the choice open, the decision is recorded so future rules can use it. One harness produces one primary output; multiple required actions are routed to distinct downstream harnesses. A skill-writing step returns the skill text; a later step performs any repository write after review gates pass. Every harness inherits **Core skills** resolved via `catalogs/skills.json`. Negative constraints live in deterministic gates. The harness loop is dynamic in step sequence (driven by Ledger state, rules, and the **Failure catalog** at `catalogs/failures.json`) while remaining bounded: agents stay stateless and the harness remains the single driver. A wider card covering more than one step is allowed when explicitly chosen. Every agent produces a **Handoff**. Deterministic-gates-first is a Harness runtime invariant. Output format is selected dynamically from `catalogs/output_formats.json` according to recipient (human vs model) and model constraints (context size, preferred structure). Hard-bound baseline formats are `state_of_union_card` (human turns) and `compact_ledger_delta` (machine/handoff turns); context-tier branching is deferred until a second model exists. Anti-drift enforcement is a set of Deterministic gates drawn from the **Tools catalog** and the **Gates catalog**. Agents remain stateless; the Ledger on disk is the only durable state. External reviewers may use GitHub MCP to read/write the repository; future external sources enter only as untrusted payloads that pass deterministic gates. The single 6-step loop covers PR reviews, WebUI turns, and future external inputs. Language in skills, gates, and handoffs stays agnostic and stateless; model names appear only as selectable catalog entries.

## Gate rollout rule

Every new deterministic gate starts scoped to the files and inputs on which it has been tested. Existing source-of-truth files are updated to pass the gate before that gate becomes a required check in CI. Any exception entry requires an exact target identifier, a documented reason explaining why rewording is insufficient, and a matching note recorded in the same change.

## Plan catalog (schema and starter entries)

The plan itself is a catalog. An agent reads the catalog and iterates open items. Each entry carries:
- id (stable)
- title
- status (open | complete | deferred)
- milestone
- related_files (list)
- acceptance (short)

Starter entries (first open items):
- id: m0-domain-term-ci
  title: Domain-term CI check
  status: complete
  milestone: 0
  related_files: [harness/run_gates.py, GLOSSARY.md]
  acceptance: CI flags a new bolded domain term that lacks a glossary definition
- id: m0-history-ci
  title: Conversation-history CI check
  status: complete
  milestone: 0
  related_files: [harness/]
  acceptance: CI flags a projected prompt payload that carries raw conversation history keys or text
- id: m0-sot-skill
  title: Single-source-of-truth skill or CI check
  status: complete
  milestone: 0
  related_files: [harness/run_gates.py]
  acceptance: A deterministic check flags a change that introduces a domain term or planned file without a same-commit update to PLAN.md or GLOSSARY.md
- id: m0-drift-gate
  title: Source-of-truth drift gate
  status: complete
  milestone: 0
  related_files: [harness/run_gates.py]
  acceptance: A deterministic gate flags a proposed update that changes domain language or architecture without a source-of-truth update flag
- id: m0-file-rel-catalog
  title: Implement file-relationship catalog as data
  status: complete
  milestone: 0
  related_files: [catalogs/file_relationships.json, harness/reflect_readme.py]
  acceptance: Reflection loop reads the catalog and reflects only when the catalog lists the target

The full checklist below remains the human-readable view until the catalog is the primary store. When the catalog exists as data, the reflection loop reads it.


## Deferred follow-on items (recorded, not in this PR)

- Wire live harness step deltas into source_of_truth_drift_check and handoff_presence_gate (beyond the current synthetic examples).
- Full enforcement of planned governance, security, lockfile, coverage, and multi-agent catalog items stays deferred.

## README Reflection Loop and Handoff Presence Gate

README reflection loop: a dedicated entry point outside the main 6-step loop reads current milestone status from `PLAN.md` and writes a concise summary into `README.md` on schedule or before merge to `main`. Milestone names are parsed dynamically from `PLAN.md`; none are hardcoded. `README.md` stays a derived summary of `PLAN.md`, while `PLAN.md` remains the single source of truth. No agent in the main loop updates `README.md`.

Handoff presence gate: a deterministic check in `harness/run_gates.py` and in the commit path of `harness/harness.py` verifies that every primary-output delta includes a non-empty `handoff_summary`. The check runs against real deltas produced by the harness and rejects empty or missing summaries. Dummy sample deltas are not used.

Anti-hardcoding gate: a deterministic check flags hardcoded dummy delta literals and hardcoded milestone names in harness files.






## Disagreeable harness (design)

The disagreeable harness is a deterministic adversarial challenge on candidate outputs or claims. A payload that carries a claim or output must also carry at least one challenge marker (`challenge`, `second_opinion`, or `adversarial_review`). The check lives in `harness/run_gates.py` as `disagreeable_harness_check` and returns True on hit. No new architecture layer is added; the single 6-step loop remains unchanged.

## Disagreeable crawl (design)

The disagreeable crawl is a deterministic check on fetched or crawled source inputs. A payload that carries a source or url must also carry the trust markers `source_url`, `fetched_at`, and `content_hash`. The check lives in `harness/run_gates.py` as `disagreeable_crawl_check` and returns True on hit. No new architecture layer is added; the single 6-step loop remains unchanged.

## Multi-source pipeline (design)

The multi-source pipeline is a deterministic check on ordered source inputs. A payload that carries a sources list must include source_id, order, and content for each source, with orders forming a contiguous sequence starting at 0. The check lives in `harness/run_gates.py` as `multi_source_pipeline_check` and returns True on hit. No new architecture layer is added; the single 6-step loop remains unchanged.

## Prioritization (dynamic)

Open items are ordered by compounding value. High-compound items (deterministic gates, catalogs as data, single source of truth) come before lower-compound items (full model adapters, multi-source pipelines). The disagreeable harness and disagreeable crawl stay in Milestone 0. Simple design-to-data items may be combined in one change. Looking at other repositories for reusable pieces requires a deterministic gate pass before any code is copied.

## Catalog-backed roadmap (planned)

The plan will move from a prose checklist to a catalog of open items. Each item carries a priority score. The harness iterates the highest-priority open item. Milestones group related tools, checks, and catalog entries. Full scoring and the move of all milestones into catalog entries stay in a later slice.

## Tools catalog (data)

The **Tools catalog** is migrated to `catalogs/tools.json` and validated against the strict Draft 2020-12 schema at `catalogs/schemas/tools.json`. Active and planned tools (`ruff`, `mypy`, `vulture`, `deptry`, `pre-commit`, `pyright`, `pydantic`, `instructor`, `guardrails-ai`, `deepeval`, `ragas`, `langfuse`, `arize-phoenix`, `opentelemetry`, `langgraph`, `tenacity`, `litellm`, `crewai`, `import-linter`, `tach`, `radon`, `xenon`) live there as structured data with their capability categories, schemas, mutability, and execution bounds. Open-source and self-hostable options are preferred.

## Templates catalog (planned / data)

A catalog of structured templates lives at catalogs/templates.json. The pull request template is active. Remaining templates are planned entries so the list is not lost to conversation history. Full template files are created when a milestone requires them. Each entry carries a milestone.

Categories:
- Planning and architecture: RFC / technical design doc, ADR, spike / research investigation.
- Execution and collaboration: task / agent handoff, AI agent context and guardrails, feature / user story issue, bug report issue.
- Code review and release: pull request, release / changelog note, deprecation and sunset notice.
- Operations, security, and reliability: operational runbook, incident postmortem / RCA, security threat model / review, onboarding and local setup checklist.

## PR metadata standards

A pull request template lives at .github/pull_request_template.md with required sections: Summary, Files Changed, Architecture & Framing Check, and Verified vs. Pending Checks. A deterministic check in harness/run_gates.py flags generic titles and missing required sections.

## Reflection target lookup (generalized)

The reflection entry point walks every relationship in catalogs/file_relationships.json and applies the listed action. Source and target come from the catalog; the action decides the reflection. The PLAN.md to README.md pair is one catalog entry.

## File-relationship catalog (planned)

A catalog of files and their related files. When a file changes, a loop looks up its related files and runs the appropriate reflection or review checks on them. The README/PLAN relationship is one entry in this catalog, not a hardcoded link in code. Implementation of the full catalog is deferred; the concept is recorded so future reflection targets can be added as data. vulture, deptry, and similar tools catch unused code and dependencies; this catalog catches “this file changed but its related files were not reviewed.”

Scope boundary: general multi-file reflection routing stays deferred until the catalog exists as data. The single 6-step main loop remains unchanged. `docs/adr/` stays in Milestone 2. Automated ADR CI enforcement stays in Milestone 4.

## ADR identification criteria and human-gate rule

A decision becomes an ADR when it meets all three conditions:
- It has hard-to-reverse impact across modules or workflows.
- It introduces surprising behavior or scope.
- It involves a real trade-off across alternatives.

A harness or agent may draft candidate ADR text in a change. Explicit human approval is required before a proposed ADR becomes accepted. Creating the `docs/adr/` directory and the initial ADR stays in Milestone 2. Automated CI enforcement that an ADR exists when the criteria trigger stays in Milestone 4.

## Governance & Quality-Gate Catalog Additions (planned / catalog entries only)

These items are recorded as catalog and plan entries. Full enforcement is deferred until a later milestone requires it. Existing tools (vulture, deptry, ruff) already appear in the Tools catalog and pre-commit configuration; the entries below extend those baselines.

- Supply chain and dependency hygiene: keep deptry in the Tools catalog and record lockfile verification plus dependency vulnerability and license checks as planned catalog entries.
- Code bloat, drift, and complexity gates: keep vulture and ruff in the Tools catalog and record cyclomatic complexity caps, module boundary checks, and strict type checks as planned catalog entries.
- Security and secret scanning: record secret scanning with push protection, validity and metadata checks for detected credentials, and static security analysis (SAST) as planned catalog and gate entries for future CI stages.
- Software composition analysis: record dependency review that flags vulnerable open-source packages and restrictive licenses as a planned catalog entry.
- Container and infrastructure-as-code scanning: record checks for Dockerfiles, Terraform, and Kubernetes manifests as planned catalog entries.
- Test integrity and anti-cheating checks: record unit and integration test suites, code coverage thresholds on changed code, end-to-end and smoke tests, and build and artifact verification as planned catalog entries.
- Protected path review rules: record CODEOWNERS-style approval for workflows, configurations, and core schemas as a planned catalog entry.
- Branch hygiene and commit rules: record signed commits, up-to-date branch requirement, linear history, conventional commit titles, and linked issue references as planned catalog entries.
- Deployment environment gates: record manual approval or post-deploy health checks before promotion as a planned catalog entry.
- Secondary automated review checks: record additional automated review evaluating logical alignment and test completeness as a planned catalog entry.

## Recommended layered structure (enforce from Day 1)

- core/ (Ledger, Harness, Deterministic gates)
- skills/ (catalog, including skills/core/ for Core skills)
- projection/ (context projection)
- adapters/ (optional coordination, secrets, model adapters, future external injection)
- Imports from adapters stay outside core. Imports from skills into projection stay behind explicit interfaces.

## Revised Core skills (materialized as living files)

Every harness and agent inherits these by default. They are living markdown files under `skills/core/` and are enforced through repository files and deterministic gates rather than hardcoded in Python.

1. Positive framing — `skills/core/positive-framing.md`
2. Scope to projected slice — `skills/core/scope-to-projected-slice.md`
3. One primary output — `skills/core/one-primary-output.md`
4. Glossary compliance — `skills/core/glossary-compliance.md`
5. Source-of-truth alignment — `skills/core/source-of-truth-alignment.md`
6. Surface disagreement — `skills/core/surface-disagreement.md`
7. Compact handoff — `skills/core/compact-handoff.md`

Notes from review: Deterministic-gates-first is a Harness invariant. Core skills live as files under skills/core/ so any harness can load them the same way as subagent skills. Negative-framing detector runs on both projected context and handler output (handoff_summary) before commit. The detector uses word-boundary matching so substrings such as "whenever" stay distinct from the listed term. A shared entry point (`harness/run_gates.py`) runs the negative-framing detector, the stateful_drift_detector, the handoff presence gate, the anti-hardcoding gate, and the domain-term check against source-of-truth files and real deltas for local and CI use.

## Workspace files

- `.gitignore` — ignores local Python bytecode/test caches (`__pycache__/`, `*.py[cod]`, `.pytest_cache/`) and runtime `ledger/current.json` artifacts.
- `AGENTS.md` — root workspace rule file referencing the seven living files under `skills/core/` in place so new Antigravity conversations load them automatically while keeping the single 6-step loop and layered structure unchanged.
- Superseded legacy `glossary-skill.md` at the repository root is removed, replaced by `skills/core/glossary-compliance.md` and `domain_term_check` in `harness/run_gates.py`.

## External review notes (2026-12-03)

- Dry-run harness is the correct vertical slice.
- Next ordered steps:
  1. [x] Persist Ledger commit to disk.
  2. [x] Materialize the 7 Core skills.
  3. [x] Wire minimal CI workflow.
  4. [x] Add stateful_drift_detector.
  5. [x] Record governance catalog additions.
  6. [x] Record ADR identification criteria and human-gate rule.
  7. [x] Add README reflection loop (dynamic) and handoff presence gate (real deltas).
  8. [x] Record file-relationship catalog as a planned entry.
  9. [x] Record plan catalog schema and starter entries.
  10. [x] Record remaining security, quality, and governance checks as planned catalog entries.
- Single 6-step loop only. README reflection runs outside that loop.
- Load state remains strictly bound to local ledger/ files.

## Immediate next steps (confirmed)

1. [x] Lock the Ledger & State-of-Union Card Schema.
2. [x] Build the Dry-Run Harness Loop.
3. [x] Persist Ledger commit to disk.
4. [x] Materialize the 7 Core skills.
5. [x] Wire minimal CI workflow.
6. [ ] Introduce a Model Capability Catalog & First Live Model Adapter — deferred.
7. [x] Add stateful_drift_detector.
8. [x] Record governance catalog additions.
9. [x] Record ADR identification criteria and human-gate rule.
10. [x] Add README reflection loop (dynamic) and handoff presence gate (real deltas).
11. [x] Record file-relationship catalog as a planned entry.
12. [x] Record plan catalog schema and starter entries.
13. [x] Record remaining security, quality, and governance checks as planned catalog entries.

Safe boundary: hard-bind only `state_of_union_card` and `compact_ledger_delta` in `catalogs/output_formats.json` and keep zero active models in `catalogs/models.json` for now.

## Anti-drift enforcement strategy (Day 1)

Tools and gates live in catalogs and run as Deterministic gates on every commit / PR.

- Dead code & orphaned files: vulture + deptry.
- Strict module boundaries: import-linter or tach contracts (planned).
- Contract & schema enforcement: pyright (strict) + Pydantic.
- Complexity & bloat: ruff + radon / xenon (planned).
- Automated integration: pyproject.toml + .pre-commit-config.yaml + .github/workflows/gates.yml.
- Negative-framing detector, stateful_drift_detector, handoff presence gate, anti-hardcoding gate, and domain-term check live in the Gates catalog.
- README reflection runs as a dedicated entry point and parses milestone status dynamically.
- File-relationship catalog and plan catalog are recorded as planned entries so future targets and open items are data.
- Security, supply-chain, test-integrity, branch-hygiene, and deployment-gate checks are recorded as planned catalog entries.

## Starter catalogs (human-readable for now)

### Plan catalog (starter)
See the Plan catalog section above for schema and first open items.


### Output formats catalog (migrated to data)
Hard-bound Milestone 0 output formats (`state_of_union_card` for humans, `compact_ledger_delta` for machines) are migrated from legacy `catalogs/choice.json` into `catalogs/output_formats.json`, validated against `catalogs/schemas/output_formats.json`. Legacy `catalogs/choice.json` is dismantled.

### Skills catalog (migrated to data)
Core skills (seven living files under `skills/core/`) and step skills (`skills/init-microstep.md`) are registered in `catalogs/skills.json`, validated against `catalogs/schemas/skills.json`, and resolved dynamically by `harness/skills.py`.

### Models catalog (migrated to data)
Starter provider-agnostic model slots (`local_gpu_default`, `coordination_routed_default`, planned) live in `catalogs/models.json`, validated against `catalogs/schemas/models.json`, with zero `"active"` entries until a live adapter milestone activates model selection.

### Harnesses catalog (migrated to data)
Starter harness variants (`dev`, `prod`, `ci_review`) and environment bounds (`local`, `cloud_computer`, `github`) live in `catalogs/harnesses.json`, validated against `catalogs/schemas/harnesses.json`.

### Routers catalog (migrated to data)
Deterministic-rules-first routing (`deterministic_rule_router`), optional coordination layers (`litellm`, `langgraph`, `crewai`), and planned multi-model `council_reducer` rules live in `catalogs/routers.json`, validated against `catalogs/schemas/routers.json`.

### Resilience catalog (migrated to data)
Active gate-blocking and planned schema-retry, model-fallback, and loop-halt escalation policies live in `catalogs/resilience.json`, validated against `catalogs/schemas/resilience.json`.

### Gates catalog (migrated to data)
Starter active and planned deterministic gates live in `catalogs/gates.json`, validated against `catalogs/schemas/gates.json`, and are loaded and executed dynamically by `harness/run_gates.py`.

### Failure catalog (migrated to data)
Active failure-mode safeguard rules (`missing_handoff`, `source_of_truth_mismatch`, `raw_conversation_history`, `negative_framing`) and planned failure conditions are migrated from prose and legacy `catalogs/failure.json` into `catalogs/failures.json`, validated against `catalogs/schemas/failures.json`, and evaluated dynamically by `harness/run_gates.py`. Legacy `catalogs/failure.json` is removed.

### Principles catalog (starter)
- Positive framing in outputs; negative constraints in gates
- Deterministic gates before any model
- One primary output per harness
- Stateless agents; state only in Ledger (disk)
- Source of truth updated in the same turn as the decision
- Fallible layers; surface disagreement
- Language stays agnostic and stateless
- Gate rollout rule
- ADR human gate
- README.md is a derived summary of PLAN.md
- File relationships and plan items live in catalogs

### Tools catalog (migrated to data)
Starter active and planned tools are migrated from prose into `catalogs/tools.json`, validated against `catalogs/schemas/tools.json`.

### Catalog meta-description (starter)
- Required now: list of entries
- Later: stable global identifier, optional local weights
- Preferred file format: JSON (matching `catalogs/meta.json` and active `catalogs/*.json` files)
- Plan catalog entries carry id, title, status, milestone, related_files, acceptance
- File-relationship catalog entries list a file and the related files that must be re-checked when it changes

## Milestone 0 — Foundations (current)

- [x] Create repository
- [x] Write teaching **GLOSSARY.md**
- [x] Write this plan
- [x] Add CI that flags a new bolded domain term in source-of-truth files that lacks a definition in **GLOSSARY.md** (wider code/doc scanning remains planned)
- [x] Add CI that fails if any **Agent** prompt contains raw conversation history
- [x] Add a skill (or CI check) that enforces the single-source-of-truth rule
- [x] Add a deterministic gate that detects drift between a proposed update and the current source of truth
- [x] Document the mechanism for identifying future ADRs and requiring a human gate; CI enforcement stays in Milestone 4
- [x] Discuss and design the disagreeable harness
- [x] Discuss and design the disagreeable crawl
- [x] Design the **Choice catalog** as data
- [x] Design a **Failure catalog** as data
- [x] Design a **Principles catalog**
- [x] Design a **Secrets catalog** concept
- [x] Design a **Tools catalog**
- [x] Design a **Gates catalog**
- [x] Design a **Catalog meta-description**
- [x] Design the multi-source pipeline
- [x] Materialize Core skills as living files
- [x] Add negative-framing detector
- [x] Add stateful_drift_detector
- [x] Record governance catalog additions
- [x] Record ADR identification criteria and human-gate rule
- [x] Add README reflection loop (dynamic) and handoff presence gate (real deltas)
- [x] Record file-relationship catalog as a planned entry
- [x] Record plan catalog schema and starter entries
- [x] Record remaining security, quality, and governance checks as planned catalog entries
- [x] Implement the file-relationship catalog as data and wire the reflection loop to consult it
- [x] Add safeguards for common failure modes
- [x] Record Coordination layer as an optional catalog entry
- [x] Plan agnostic versions of common tooling
- [x] Record the multi-user agnostic requirement in concrete form
- [x] Design output-format selection rules
- [x] Lock Ledger & state-of-union card schema
- [x] Build dry-run harness loop
- [x] Persist Ledger commit to disk
- [x] Wire CI for deterministic gates
- [x] Add baseline pyproject.toml and .pre-commit-config.yaml

## Milestone 1 — Deterministic Ledger + Harness (no LLM)

Goal: a pure synchronous loop can walk a dummy state from INIT to COMPLETE with full crash-recovery replayability. The **Harness** stays deterministic for this milestone. Distinguish **Dev harness** from **Prod harness** in the design. The step sequence is driven by the current Ledger entry.

Files to create (in order):
1. `ledger/schema.json` — canonical state schema (created)
2. `harness/harness.py` — microstep harness (created; atomic UTF-8 disk persist done; handoff presence checked before commit)
3. `harness/handlers/init.py` — dummy handler (created; walks INIT to COMPLETE from Ledger state)
4. `tests/test_replay.py` — crash-recovery test (created)

Exit condition: harness can be killed at any point and resume from the last committed **Ledger** state on disk. All **Deterministic gates** run before any model is involved. Load state reads only from local ledger/ files.

## Milestone 2 — Context Projection + Schema Validation + Docs Foundation

Goal: every **Agent** call receives only a projected context and must return a schema-valid payload. Stand up the documentation structure that will eventually retire this plan.

Files to create:
1. `projection/project.py` (and `projection/__init__.py`) — pure Ledger-to-context projection with explicit interfaces (created)
2. `schemas/step_decision.json` — canonical step-decision JSON Schema draft/2020-12 aligned with `schemas/compact_ledger_delta.json` (created)
3. `harness/validate.py` — deterministic JSON Schema validator wired into step 5 of `harness/harness.py` (created)
4. `tests/test_projection_and_validation.py` — unit tests for projection purity and step-decision schema validation (created)
5. `docs/architecture.md` — concise architecture overview covering the single 6-step loop, stateless agents, disk Ledger, deterministic gates, and catalogs as data (created)
6. `docs/adr/` directory + `docs/adr/0001-deterministic-six-step-harness.md` — initial candidate ADR marked Proposed awaiting ADR human gate approval (created)

## Milestone 3 — First Skill + Single-Model Loop + Gate Ratchet Seed

Goal: one real **Skill** drives a single model through a complete microstep under the **Harness**. When a model is required to cross a gap that no **Deterministic gate** can handle, a second review step decides whether the choice should become a new **Deterministic gate**.

Slice 3A (First Skill Contract + Projection/Harness Wiring + Gate Ratchet Seed, zero-model):
1. `skills/init-microstep.md` — first versioned step **Skill** contract inheriting all seven **Core skills** and targeting `schemas/step_decision.json` (created)
2. `harness/skills.py` — deterministic skill contract resolver, validator, and compact projection summary loader (created)
3. `harness/gates.py`, `harness/validate.py`, `harness/harness.py`, `harness/run_gates.py`, `projection/project.py` — wire explicit skill loading into step 2, add `stateful_drift_detector`, projected payload history checks, `validate_ledger_state`, real-artifact `HANDOFF.md`/skill/catalog checks, non-short-circuiting gate execution, and **Gate ratchet check** seed (`gate_ratchet_check`) while preserving the single 6-step loop and keeping `catalogs/choice.json` `"models": []` (updated)
4. `tests/test_skill_and_gate_seed.py` — unit tests for skill contracts, explicit projection/harness wiring, layer purity, tightened validation/gates, and **Gate ratchet check** (created)

Slice 3B (Pluggable Single-Step Handler Seam, zero-model, merged on `main` at `a4c0e105a9065571a9495ba268548830343204b2`):
1. `harness/harness.py` — wire an injectable `StepHandler` callable into step 4 while defaulting to `init_handler` and keeping step 3 pre-call gates, step 5 schema/output/Ledger validation, and `catalogs/choice.json` `"models": []` unchanged (updated)
2. `tests/test_pluggable_handler.py` — unit tests verifying default `init_handler` fallback, injected handler projected-slice isolation, disk replay and crash safety, step 3 pre-call gating, and step 5 post-call schema/policy gating (created)

Slice 3C (Milestone 3 Closeout: Gate-Ratchet and Step-Decision Helpers, zero-model, active branch `milestone3-closeout-and-ratchet`):
1. `harness/gates.py` — expose `build_gate_ratchet_record` and `evaluate_gate_ratchet` alongside `gate_ratchet_check`, and enforce conversation-history checks on gate-ratchet rationales (updated)
2. `harness/validate.py` — expose `build_step_decision`, `check_step_decision_text_gates`, and `evaluate_step_decision` alongside `validate_step_decision` and `validate_ledger_state` (updated)
3. `harness/handlers/init.py`, `harness/harness.py`, `harness/run_gates.py`, `docs/architecture.md` — delegate step-decision construction, step 5 decision evaluation, and gate-ratchet verification to the clean helper interfaces while keeping the single 6-step loop, pure `projection/` boundary, and `catalogs/choice.json` `"models": []` unchanged (updated)
4. `tests/test_milestone3_closeout.py` — unit tests covering gate-ratchet record construction/evaluation, step-decision builders/text gates/evaluation, and end-to-end 6-step harness execution (created)

## Milestone 4 — PLAN.md Retirement + Common Implementation Methods

At this point the chronological content of this file moves into:
- `docs/architecture.md`
- `docs/adr/`
- `catalogs/` and `catalogs/schemas/` (strict Draft 2020-12 JSON schemas and migrated catalog data)
- GitHub Issues (Epic #33) for remaining work slices

Completed and active Milestone 4 slices:
- Step 1 (Issue #37, merged via PR #51): centralized JSON schemas under `catalogs/schemas/` (`roles.json`, `principles.json`, `input_formats.json`, `output_formats.json`, `failures.json`, `skills.json`, `step_decision.json`, `compact_ledger_delta.json`, `state_of_union_card.json`).
- Step 2 (Issue #35, merged via PR #52): added strict Draft 2020-12 schemas `catalogs/schemas/tools.json`, `catalogs/schemas/gates.json`, `catalogs/schemas/memory.json`, and `catalogs/schemas/telemetry.json`; migrated starter tool and gate data into `catalogs/tools.json` and `catalogs/gates.json` and stripped the migrated prose lists from `PLAN.md`.
- Step 3 (Issue #34, merged via PR #53): added strict Draft 2020-12 schemas `catalogs/schemas/models.json`, `catalogs/schemas/harnesses.json`, `catalogs/schemas/routers.json`, and `catalogs/schemas/resilience.json`; migrated starter routing, execution, and resilience data into `catalogs/models.json`, `catalogs/harnesses.json`, `catalogs/routers.json`, and `catalogs/resilience.json`; trimmed migrated starter prose from `PLAN.md`.
- Step 4 (Issue #38): refactored `harness/run_gates.py` to load and execute gates and failure rules defensively from `catalogs/gates.json` and `catalogs/failures.json`; refactored `harness/skills.py` to resolve core and step skills dynamically from `catalogs/skills.json`; migrated hard-bound output formats into `catalogs/output_formats.json`; dismantled legacy `catalogs/choice.json` and `catalogs/failure.json` and repointed references to granular catalogs (`output_formats.json`, `harnesses.json`, `routers.json`, `models.json`, `skills.json`, `failures.json`); added defensive execution unit tests in `tests/test_data_driven_execution.py` while keeping the single 6-step loop in `harness/harness.py` and crash-recovery safety unchanged.

This file becomes a short pointer upon Step 6 completion. CI enforces that architecture changes update the new source of truth. Human gate required for any new ADR. Automated CI enforcement that an ADR exists when the identification criteria are met is added here.

## Enterprise guardrails (planned / catalog entries only)

These items are recorded as planned catalog entries. Full implementation is deferred. Open-source tools are preferred where they meet the need. Existing deterministic gates already cover framing, history, drift, and same-commit source-of-truth checks.

- Security and access control: open-source SSO/OIDC (Keycloak or Authentik), RBAC/ABAC permission scoping, open-source secrets with rotation (Infisical or OpenBao), ephemeral sandbox isolation (Docker or gVisor) with network egress and path-traversal controls, prompt-injection and PII filters, and tenant isolation.
- Reliability and state: open-source checkpointing (Postgres or Redis) for mid-run resume, hard iteration/token/timeout/rate ceilings, open-source routing with retries and fallbacks (LiteLLM), and idempotency keys for state-mutating tool calls.
- Observability and auditing: open-source distributed tracing (OpenTelemetry + Langfuse or Phoenix), immutable audit logs, and cost/token attribution by tenant, workflow, and agent.
- Quality and governance: schema-enforced contracts at every boundary, human-in-the-loop gates for high-stakes actions, and open-source evaluation/regression suites for prompt and model promotion.
- Deployment and operations: containerized horizontal scaling with open-source queues (Celery or Temporal), environment separation, and versioned prompt/routing tables with rollback.

## Later milestones

- Multi-model Council
- Human escalation when a Deterministic gate becomes a true blocker
- Stale-gate detection and Crawling review
- Personal vs end-user product split
- Live cost/time estimates
- Skill catalog with ranking and suggestion
- Continual growth of Deterministic gates
- Injection adapters
- Optional Coordination layer adapters
- Data files for all catalogs (JSON, matching `catalogs/meta.json`)
- Full anti-drift and governance suite running in CI
- Security, supply-chain, test-integrity, branch-hygiene, and deployment-gate checks activated from the catalog

All future files must be listed here before they are created (until Milestone 4). Any new domain term must land in **GLOSSARY.md** in the same PR. Agents are stateless; the Ledger on disk is the only durable state. Language stays agnostic and stateless. The plan is a catalog; open items are iterable. README reflection is a dedicated entry point that parses status dynamically. Handoff presence is enforced on real deltas. File relationships will live in a catalog. docs/adr/ stays in Milestone 2; ADR CI enforcement stays in Milestone 4. Gate rollout rule remains in force. Security, quality, and governance checks are recorded as planned catalog entries.
