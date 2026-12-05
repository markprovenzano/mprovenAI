# mprovenAI Plan

Single source of truth for what we build and in what order. Files and directories are created only when a milestone requires them. The **GLOSSARY.md** must be updated in the same commit whenever a new term is introduced or an existing term changes. Architecture changes must be reflected here or in `docs/architecture.md` in the same PR.

Every layer (deterministic gates, models, humans) is assumed fallible. The system must contain mechanisms that actively look for disagreement rather than assume agreement. The system is multi-user and agnostic from the start: personal settings belong only to the user who owns them. Selections (output format, model, harness, skill, coordination layer, etc.) are drawn from a specific catalog. Deterministic rules decide first; when they leave a gap, the decision is recorded so future rules can use it. One harness produces one primary output; multiple required actions are routed to distinct downstream harnesses. A skill-writing step returns the skill text; a later step performs any repository write after review gates pass. Every harness inherits **Core skills**. Negative constraints live in deterministic gates. The harness loop is dynamic in step sequence (driven by Ledger state, rules, and the **Failure catalog**) while remaining bounded: agents stay stateless and the harness remains the single driver. A wider card covering more than one step is allowed when explicitly chosen. Every agent produces a **Handoff**. Deterministic-gates-first is a Harness runtime invariant. Output format is selected dynamically from the **Output formats catalog** according to recipient (human vs model) and model constraints (context size, preferred structure). For Milestone 0 the only hard-bound formats in the catalog are `state_of_union_card` (human turns) and `compact_ledger_delta` (machine/handoff turns); context-tier branching is deferred until a second model exists. Input shapes (raw web pages, structured repo metrics, notebook dumps) are normalized via entries in the **Input formats catalog**. Anti-drift enforcement is a set of Deterministic gates drawn from the **Tools catalog**. Long term, rule-based evaluations and tests are drawn from a **Checks catalog** mapped to specific roles.

## Active Roadmap

Historical Milestones 0 through 3 (Foundations, Deterministic Ledger, Context Projection, Single-Model Loop + Gate Ratchet) are complete. The enduring system design lives in `docs/architecture.md` and `docs/adr/`.

### Milestone 4 — PLAN.md Retirement + Catalog-Backed Roadmap (Current)
- Close out the historical chronological log in this file.
- Shift all remaining open work, checks, and tools into structured entries in the Plan catalog and **Tools catalog**.
- Standardize metadata schemas for `skills/*.md` and `catalogs/tools.json`.
- Approve `docs/adr/0001-deterministic-six-step-harness.md` via the **ADR human gate**.

### Milestone 5 — Intentional Skill/Tool Selector & Dynamic Routing (Next)
- Deconstruct the monolithic choice catalog into strict `output_formats.json`, `input_formats.json`, and `harnesses.json` catalogs.
- Introduce a dedicated `catalogs/models.json` that defines static cost and rate-limit policies (`reset_interval`, `limit_thresholds`).
- Expand `ledger/schema.json` to track active telemetry and "usage remaining" to preserve the "state only in Ledger" invariant.
- Introduce a dedicated `catalogs/roles.json` that defines discrete personas (e.g., code-reviewer, security-auditor) mapped to specific step skills and entries in the **Checks catalog**.
- Update `harness/skills.py` to select step **Skill** contracts by matching metadata tags/triggers instead of a static dictionary.
- Implement a live, catalog-driven Step 4 handler (supporting local 5090/Qwen + LiteLLM cloud fallback routing) injected behind existing step 3/5 deterministic gates.

### Milestone 6 — Catalog Expansion (Notebook Ingestion)
- Process and ingest raw notebook ideas into standalone versioned **Skill** contracts (`skills/*.md`), **Tools catalog** entries, and **Checks catalog** mapping.
- Wire newly activated **Tools catalog** entries as **Deterministic gates** in `harness/run_gates.py`.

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
  status: open
  milestone: 0
  related_files: [PLAN.md, GLOSSARY.md]
  acceptance: CI flags a new bolded domain term that lacks a glossary definition
- id: m0-sot-skill
  title: Single-source-of-truth skill or CI check
  status: open
  milestone: 0
  related_files: [PLAN.md, GLOSSARY.md]
  acceptance: Any change that alters domain language or planned files updates the source of truth in the same commit
- id: m0-drift-gate
  title: Source-of-truth drift gate
  status: open
  milestone: 0
  related_files: [harness/gates.py]
  acceptance: A deterministic gate detects drift between a proposed update and the current source of truth
- id: m0-file-rel-catalog
  title: Implement file-relationship catalog as data
  status: open
  milestone: 0
  related_files: [PLAN.md, harness/reflect_readme.py]
  acceptance: Reflection loop consults the catalog instead of a hardcoded pair

## Catalogs Overview

Selectable options, rules, and relationships live as JSON data files under `catalogs/` (matching `catalogs/meta.json`).

- **Input formats catalog**: Allowed structures for incoming data ingestion.
- **Output formats catalog**: Allowed output schemas (`state_of_union_card`, `compact_ledger_delta`).
- **Harnesses catalog**: Execution loop variants (`dev`, `prod`).
- **Models catalog**: Model endpoints with static usage policies and token costs (planned for Milestone 5).
- **Roles catalog**: Agent personas mapped to specific workflows and checks (planned).
- **Checks catalog**: Verification rules, tests, and evaluations mapped to specific agent roles (planned).
- **Tools catalog**: Anti-drift and quality tools.
- **Failure catalog**: Known failure conditions consulted by gates.
- **Principles catalog**: Durable design principles.
- **Secrets catalog**: User-specific credential stores (kept out of version control).
- **Templates catalog**: Structured templates for planning and execution.
- **File-relationship catalog**: Source-to-target reflection rules.