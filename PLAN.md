# mprovenAI Plan

Single source of truth for what we build and in what order. Files and directories are created only when a milestone requires them. The **GLOSSARY.md** must be updated in the same commit whenever a new term is introduced or an existing term changes. Architecture changes must be reflected here (or in the successor source of truth) in the same PR.

Every layer (deterministic gates, models, humans) is assumed fallible. The system must contain mechanisms that actively look for disagreement rather than assume agreement. The system is multi-user and agnostic from the start: personal settings belong only to the user who owns them. Selections (output format, model, harness, skill, coordination layer, etc.) are drawn from a **Choice catalog**. Deterministic rules decide first; when they do not, the decision is recorded so future rules can use it. One harness produces one primary output; multiple required actions are routed to distinct downstream harnesses. A skill-writing step returns the skill text; a later step performs any repository write after review gates pass. Every harness inherits **Core skills**. Negative constraints live in deterministic gates. The harness loop is dynamic in step sequence (driven by Ledger state, rules, and the **Failure catalog**) while remaining bounded: agents stay stateless and the harness remains the single driver. A wider card covering more than one step is allowed when explicitly chosen. Every agent produces a **Handoff**. Deterministic-gates-first is a Harness runtime invariant. Output format is selected dynamically from the Choice catalog according to recipient (human vs model) and model constraints (context size, preferred structure). For Milestone 0 the only hard-bound formats in the catalog are `state_of_union_card` (human turns) and `compact_ledger_delta` (machine/handoff turns); context-tier branching is deferred until a second model exists. Anti-drift enforcement is a set of Deterministic gates drawn from the **Tools catalog**. Agents remain stateless; the Ledger on disk is the only durable state. External reviewers may use GitHub MCP to read/write the repository; future external sources (Docs/NotebookLM) enter only as untrusted payloads that pass deterministic gates.

## Revised Core skills (current proposed list)

Every harness and agent inherits these by default. They will be materialized as living skill files (same format and loading path as any other skill) and run through the gates before being marked active. They are not hardcoded in Python.

1. Positive framing — Describe target states and required actions in affirmative language so instructions stay free of negative constraints.
2. Scope to projected slice — Operate strictly on the minimal Ledger slice and acceptance criteria projected for the current micro-step without inventing unrequested work.
3. One primary output — Produce a single primary deliverable matching the step's target schema, expanding scope only when explicitly instructed by the Ledger slice.
4. Glossary compliance — Use established repository terms consistently and define any newly introduced domain term in the same turn.
5. Source-of-truth alignment — Emit explicit state updates whenever a micro-step changes domain language, architecture, or planned files so the Ledger remains authoritative.
6. Surface disagreement — Flag conflicts, missing prerequisites, or suspected errors across gates, models, or inputs rather than silently guessing or overriding them.
7. Compact handoff — Conclude every micro-step with a structured, self-contained summary of outcome, artifacts, and next state so a fresh stateless agent can resume without chat history.

Notes from review: Deterministic-gates-first moved to Harness invariant. Assume-fallible reframed as Surface disagreement. Scope-to-projected-slice added. Core skills will live as files under skills/core/ so any harness can load them the same way as subagent skills.

## External review notes (2026-12-03, confirmed after GitHub MCP access)

- Dry-run harness is the correct vertical slice.
- Next ordered steps confirmed:
  1. [x] Persist Ledger commit to disk (validated compact_ledger_delta written to ledger/current.json; load_state reconstructs solely from that file). Done on branch disk-persist-ledger.
  2. Materialize the 7 Core skills as living markdown files under skills/core/, run harness/gates.py against them, mark active in PLAN.md once they pass.
  3. Wire minimal CI workflow (harness/gates.py + .pre-commit-config.yaml) on push/PR.
- Handlers stay on a narrow contract (projected_slice → validated_output_schema).
- GitHub MCP requires no special Harness plumbing; the repository on disk is already the single source of truth. MCP reads/writes files and triggers the same gates on commit.
- Future external injection adapter (Docs/NotebookLM) must implement a single read-only catalog contract: (source_ref, cursor_or_hash) → normalized_untrusted_payload (plain markdown/JSON + provenance + content hash). The Harness passes that payload through deterministic gates before any projection or commit. External sources never write directly to ledger/.
- Load state remains strictly bound to local ledger/ files. External connectors are input producers that enter at the start of a normal micro-step.
- Glossary CI and source-of-truth drift scripts wait until a real model adapter is writing deltas.

## Immediate next steps (confirmed)

1. [x] Lock the Ledger & State-of-Union Card Schema — schemas created.
2. [x] Build the Dry-Run Harness Loop (Zero-Model Vertical Slice) — harness files created.
3. [x] Persist Ledger commit to disk so a fresh harness reloads from the file alone. ledger/current.json is the file; load_state() reads it.
4. [ ] Materialize the 7 Core skills as living skill files under skills/core/ and run them through the gates.
5. [ ] Wire minimal CI workflow (harness/gates.py + pre-commit) on push/PR.
6. [ ] Introduce a Model Capability Catalog & First Live Model Adapter — deferred until the above exist.

Safe boundary: hard-bind only `state_of_union_card` and `compact_ledger_delta` in the Choice catalog for now. Defer context-tier branching until a second model with different limits is actually added.

## Anti-drift enforcement strategy (Day 1)

Tools live in the **Tools catalog** and run as Deterministic gates on every commit / PR.

- Dead code & orphaned files: vulture + deptry (block unused functions, leftover scaffolding, unused dependencies).
- Strict module boundaries: import-linter or tach contracts (no cross-imports between independent systems, no circular dependencies, no bypass of core orchestrators).
- Contract & schema enforcement: pyright (strict) + Pydantic (extra="forbid") so unapproved or legacy fields fail fast.
- Complexity & bloat: ruff (unused args, McCabe) + radon / xenon thresholds so files and functions stay modular.
- Automated integration: pyproject.toml + .pre-commit-config.yaml baseline that runs the suite before code hits main.

Recommended layered structure (enforce from Day 1):
- core/ (Ledger, Harness, Deterministic gates)
- skills/ (catalog, including skills/core/ for Core skills)
- projection/ (context projection)
- adapters/ (optional coordination, secrets, model adapters, future external injection)
- No imports from adapters into core. No imports from skills into projection except via explicit interfaces.

## Starter catalogs (human-readable for now)

These lists capture what we have gathered so far so they survive the conversation context. They are not yet separate data files. Future catalogs prefer YAML for human readability with machine parseability. Stable identifiers and optional weights come later.

### Choice catalog (starter)
- Models: local (GPU), Grok, Gemini, Antigravity, others via coordination layer
- Harnesses: Dev harness, Prod harness
- Skills: Core (the seven above, to be living files under skills/core/), orchestrator (root), subagent (skills/ catalog)
- Output formats (hard-bound for Milestone 0): state_of_union_card (human turns), compact_ledger_delta (machine/handoff turns). Deferred: minimal card (small-context), full structured payload (large-context), structured card, human-readable summary, code-only, button-to-run, copy, hide
- Environments: local, cloud computer, GitHub
- Coordination layers: LiteLLM, LangGraph, CrewAI (optional)
- Password stores / secrets adapters: Bitwarden, OS keyring, others (user-specific, outside public repo)
- UI elements: button-to-run, verbosity control
- Handoff procedures: default compact card, skill-specific, multi-step wider card
- Tools: vulture, deptry, import-linter / tach, pyright, Pydantic, ruff, radon / xenon, pre-commit
- External injection adapters (future): Google Docs, NotebookLM (read-only, untrusted payload contract)

### Failure catalog (starter)
- Drift
- Hallucination
- Bloat
- Model unavailable
- Infinite loop / max iterations exceeded
- Negative framing in prompt or output
- Source-of-truth mismatch
- Glossary term missing
- Missing handoff
- Output format mismatch (wrong recipient or context size)
- Dead code or unused dependency
- Import boundary violation
- Schema extra field
- Complexity threshold exceeded
- External payload bypassed gates

### Principles catalog (starter)
- Positive framing in outputs; negative constraints in gates
- Deterministic gates before any model (Harness invariant)
- One primary output per harness (wider card only when explicitly chosen)
- Stateless agents; state only in Ledger (disk)
- Source of truth updated in the same turn as the decision
- Fallible layers; surface disagreement rather than assume agreement
- Output format selected dynamically by recipient and model constraints (hard-bind only two formats in the catalog until second model exists)
- Anti-drift tools run as Deterministic gates on every commit
- Handlers use a narrow contract (projected_slice → validated_output_schema)
- Load state reads only from local ledger/ files; external sources are untrusted inputs

### Secrets catalog (note)
- User-specific only. Never stored in a public repository.
- Adapters (Bitwarden, OS keyring, etc.) are selectable from the Choice catalog; the secrets themselves stay outside source control.

### Tools catalog (starter)
- vulture (dead code)
- deptry (unused dependencies)
- import-linter or tach (module boundaries)
- pyright strict + Pydantic extra=forbid (schema enforcement)
- ruff (unused args, McCabe complexity)
- radon / xenon (complexity thresholds)
- pre-commit (integration)

### Catalog meta-description (starter)
- Required now: list of entries
- Later: stable global identifier, optional local weights, model-to-task affinity, human-readable label, type-specific fields (skills vs models vs handoffs vs principles vs secrets vs tools vs output formats)
- Preferred file format: YAML
- Secrets catalogs are always user-local and excluded from public repositories
- Output-format entries carry recipient type (human / model) and constraint tags. For Milestone 0 only two formats are hard-bound in the catalog.
- Tools catalog entries carry the gate they implement and the CI hook that runs them.
- External injection adapters implement (source_ref, cursor_or_hash) → normalized_untrusted_payload.

## Milestone 0 — Foundations (current)

- [x] Create repository
- [x] Write teaching **GLOSSARY.md**
- [x] Write this plan
- [ ] Add CI that fails if a new *domain* term appears in code or docs that is not defined in **GLOSSARY.md** (ordinary English words are ignored; the check is not a general spellchecker)
- [ ] Add CI that fails if any **Agent** prompt contains raw conversation history
- [ ] Add a skill (or CI check) that enforces the single-source-of-truth rule: any change that introduces or alters domain language, architecture, or planned files must update **PLAN.md** / **GLOSSARY.md** (later **docs/architecture.md** + ADRs) in the same commit
- [ ] Add a deterministic gate that detects drift between a proposed update and the current source of truth before the update is accepted
- [ ] Document the mechanism for identifying future ADRs (hard-to-reverse + surprising + real trade-off) and requiring a human gate before they are accepted; enforce via CI that an ADR exists when the rule triggers
- [ ] Discuss and design the disagreeable harness (a harness variant or mode whose job is to actively look for problems with the current plan, code, or gates)
- [ ] Discuss and design the disagreeable crawl (a crawling review process that surfaces potential drift or disagreement even when no single gate has failed)
- [ ] Design the **Choice catalog** (models, harnesses, skills, output formats, environments, UI elements, coordination layers, handoff procedures, tools, etc.) as data so preferences are not hardcoded. Currently described in prose; future entries will carry stable identifiers and optional weights. Prefer YAML. Output-format entries include recipient type and constraint tags. Hard-bind only state_of_union_card and compact_ledger_delta in the catalog for now.
- [ ] Design a **Failure catalog** (drift, hallucination, bloat, model unavailable, infinite loop, missing handoff, output format mismatch, dead code, import violation, schema extra field, complexity exceeded, external payload bypassed gates, and others) as data that deterministic gates consult. The catalog can grow without code changes.
- [ ] Design a **Principles catalog** for durable design principles consulted as data (not agent state).
- [ ] Design a **Secrets catalog** concept: user-specific credential stores and adapters (Bitwarden, OS keyring, etc.) that live entirely outside any public repository. The core system only knows that a secrets adapter may be selected.
- [ ] Design a **Tools catalog** for anti-drift and quality tools that run as Deterministic gates.
- [ ] Design a **Catalog meta-description** that defines the required fields for any catalog (now: list of entries; later: stable identifiers, local weights, type-specific fields). Different catalog types may have their own meta-entries.
- [ ] Design the multi-source pipeline: work done outside the trusted harness (Gemini + Google Docs, NotebookLM, GitHub, etc.) can be injected back into the single source of truth once a trusted harness is available, under deterministic checks. GitHub MCP is already available to external reviewers and requires no special plumbing. Future Docs/NotebookLM adapters use the untrusted-payload contract.
- [ ] Begin codifying **Core skills** that every harness inherits (current proposed list above). Materialize as living files in skills/core/ and run through gates. Orchestrator skills at root inherit core; subagent-specific skills in a `skills/` catalog
- [ ] Add the negative-framing detector as a deterministic gate that runs on projected context and on any proposed skill or output text before commit
- [ ] Add safeguards for common failure modes: model unavailable, max-iteration / infinite-loop protection, and explicit handoff limits
- [ ] Record that a **Coordination layer** (LiteLLM, LangGraph, CrewAI, or equivalent) is an optional catalog entry preferred long-term for usage tracking and routing, not a required dependency
- [ ] Plan agnostic versions of common tooling (local models, GitHub, docs injection, optional coordination layers) so the system can be tested on one user's setup and later run for end users without personal hardcoding
- [ ] (Later) Record the multi-user agnostic requirement in concrete form: core code and defaults contain no personal model, tool, or preference choices; each user has an isolated **User configuration**
- [ ] Design output-format selection rules (deterministic first) that choose structure according to recipient (human vs model) and model constraints (context size). Include a state-of-union card for human conversation turns. Hard-bind only two formats in the catalog until second model exists.
- [x] Lock Ledger & state-of-union card schema (step 1 of immediate next steps) — schemas created
- [x] Build dry-run harness loop with zero-model vertical slice (step 2) — harness files created
- [x] Persist Ledger commit to disk — ledger/current.json + load_state() in harness/harness.py
- [ ] Materialize Core skills as living files under skills/core/ and run through gates
- [ ] Wire CI for deterministic gates including anti-drift tools (step 3) — baseline configs created
- [x] Add baseline pyproject.toml and .pre-commit-config.yaml that runs the anti-drift suite

## Milestone 1 — Deterministic Ledger + Harness (no LLM)

Goal: a pure synchronous loop can walk a dummy state from INIT to COMPLETE with full crash-recovery replayability. The **Harness** stays deterministic for this milestone. Distinguish **Dev harness** (works on the system) from **Prod harness** (works in the system for end users) in the design even if only the deterministic core is implemented first. The step sequence is driven by the current Ledger entry, not hard-coded.

Files to create (in order):
1. `ledger/schema.json` — canonical state schema (created)
2. `harness/harness.py` — microstep harness that reads state, calls a handler, runs **Deterministic gates**, validates delta, commits (created; disk persist done via ledger/current.json)
3. `harness/handlers/init.py` — dummy handler (created)
4. `tests/test_replay.py` — crash-recovery test

Exit condition: harness can be killed at any point and resume from the last committed **Ledger** state on disk. All **Deterministic gates** run before any model is involved. Load state reads only from local ledger/ files.

## Milestone 2 — Context Projection + Schema Validation + Docs Foundation

Goal: every **Agent** call receives only a projected context and must return a schema-valid payload. Stand up the documentation structure that will eventually retire this plan.

Files to create:
1. `projection/project.py` — pure `project_context(state, step_name)` function
2. `schemas/step_decision.json` — first typed output schema
3. `harness/validate.py` — rejects non-schema-compliant responses
4. `docs/architecture.md` — high-level module/seam description (starts as a short pointer back to this plan)
5. `docs/adr/` directory + `docs/adr/0001-harness-deterministic-first.md` (first ADR if the harness decision qualifies)

## Milestone 3 — First Skill + Single-Model Loop + Gate Ratchet Seed

Goal: one real **Skill** drives a single model through a complete microstep under the **Harness**. When a model is required to cross a gap that no **Deterministic gate** can handle, a second review step (another model family or human) decides whether the choice was correct and whether it should become a new **Deterministic gate**.

## Milestone 4 — PLAN.md Retirement + Common Implementation Methods

At this point the chronological content of this file moves into:
- `docs/architecture.md` (living architecture overview)
- `docs/adr/` (hard decisions)
- GitHub Issues (or equivalent issue tracker) for remaining work slices

This file becomes a short pointer. CI enforces that architecture changes update the new source of truth. Human gate required for any new ADR.

## Later milestones

- Multi-model **Council** for high-leverage steps (only after deterministic gates)
- Human escalation when a **Deterministic gate** becomes a true blocker or consensus fails
- Stale-gate detection and **Crawling review**: checks that surface **Deterministic gates**, glossary entries, or ADRs that no longer match observed behavior or the source of truth; escalation rather than auto-fix
- Personal vs end-user product split (core remains fully agnostic; user configurations are isolated)
- Live cost/time estimates
- Skill catalog with ranking and suggestion
- Continual growth of **Deterministic gates** so models only make tiny decisions not yet covered by a gate
- Explicit support for multiple model families so disagreement among them can be used as a signal
- Self-building loop that can propose next concrete changes against the locked rules
- Injection adapters for external sources (Google Docs, NotebookLM, etc.) that implement the untrusted-payload contract and pass deterministic checks before any commit. GitHub MCP is already in use by external reviewers and requires no special adapter.
- Optional **Coordination layer** adapters (LiteLLM, LangGraph, CrewAI, etc.) selected from the catalog
- Agnostic local-model and cloud-tooling paths so the system can be exercised on one developer's hardware and later packaged for end users
- Data files for the Choice catalog, Failure catalog, Principles catalog, Tools catalog, and Catalog meta-description with stable identifiers (prefer YAML)
- User-local Secrets catalog adapters (never in public repos)
- Dynamic output-format selection with deterministic gates and a state-of-union card for human turns (context-tier branching after second model)
- Model capability catalog and first live model adapter (after gates and living skills exist)
- Full anti-drift suite (vulture, deptry, import-linter, pyright, ruff, radon, pre-commit) running in CI

All future files must be listed here before they are created (until Milestone 4). Any new domain term must land in **GLOSSARY.md** in the same PR. The **Harness** may later be realized as either a pure deterministic loop or a tightly-scoped agent whose only job is to drive the next micro-step; the choice is recorded in an ADR when it is made. **Harness** is preferred; runner is acceptable when the context is clearly the loop. **Dev harness** works on the system; **Prod harness** works in the system. Core skills inherited by all and live as files under skills/core/; orchestrator skills at root inherit core; subagent skills in `skills/` catalog. A skill-writing harness returns text; a later harness performs the repository write. The revised Core skills list is the current proposal and will be materialized as living files. Deterministic-gates-first is a Harness invariant. Secrets catalogs are user-specific and outside public repositories. Catalogs currently live as prose; future catalogs are YAML data files. Principles live in a catalog and are not agent state. Output format is selected dynamically by recipient and model constraints; for now only state_of_union_card and compact_ledger_delta are hard-bound in the catalog. Agents are stateless; the Ledger on disk is the only durable state. Disk persist is done: ledger/current.json + load_state() in harness/harness.py. Immediate next steps are living core skills under skills/core/, then minimal CI. Anti-drift tools live in the Tools catalog and run as Deterministic gates. Ledger and output schemas, dry-run harness loop with disk persist, and baseline tool configs now exist. GitHub MCP is available to external reviewers and requires no special plumbing. Future external sources use the untrusted-payload contract and never write directly to ledger/.
