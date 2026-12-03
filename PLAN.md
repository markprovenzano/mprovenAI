# mprovenAI Plan

Single source of truth for what we build and in what order. Files and directories are created only when a milestone requires them. The **GLOSSARY.md** must be updated in the same commit whenever a new term is introduced or an existing term changes. Architecture changes must be reflected here (or in the successor source of truth) in the same PR.

Every layer (deterministic gates, models, humans) is assumed fallible. The system must contain mechanisms that actively look for disagreement rather than assume agreement. The system is multi-user and agnostic from the start: personal settings belong only to the user who owns them. Selections (output format, model, harness, skill, coordination layer, etc.) are drawn from a **Choice catalog**. Deterministic rules decide first; when they do not, the decision is recorded so future rules can use it. One harness produces one primary output; multiple required actions are routed to distinct downstream harnesses. A skill-writing step returns the skill text; a later step performs any repository write after review gates pass. Every harness inherits **Core skills** (starting with positive framing and handoff). Negative constraints live in deterministic gates. The harness loop is dynamic in step sequence (driven by Ledger state, rules, and the **Failure catalog**) while remaining bounded: agents stay stateless and the harness remains the single driver. A wider card covering more than one step is allowed when explicitly chosen. Every agent produces a **Handoff**.

## Proposed Core skills (starter list for iteration)

Every harness and agent inherits these by default. The list is open for refinement until locked.

1. Positive framing — outputs describe what to do; negative constraints live in deterministic gates.
2. Handoff — every agent produces a compact handoff so a fresh agent can continue without conversation history.
3. Source-of-truth update — any change to domain language, architecture, or planned files updates PLAN.md / GLOSSARY.md (or successor) in the same turn.
4. Assume fallible layers — treat deterministic gates, models, and humans as capable of being wrong; surface disagreement rather than assume agreement.
5. One primary output — default is one primary output per harness; wider cards only when explicitly chosen.
6. Deterministic gates first — all zero-token checks run before any model is invoked.
7. Glossary compliance — new domain terms are defined in GLOSSARY.md before or in the same turn they appear.

## Starter catalogs (human-readable for now)

These lists capture what we have gathered so far so they survive the conversation context. They are not yet separate data files. Future catalogs prefer YAML for human readability with machine parseability. Stable identifiers and optional weights come later.

### Choice catalog (starter)
- Models: local (GPU), Grok, Gemini, Antigravity, others via coordination layer
- Harnesses: Dev harness, Prod harness
- Skills: Core (positive framing, handoff, source-of-truth update, assume fallible, one primary output, deterministic gates first, glossary compliance), orchestrator (root), subagent (skills/ catalog)
- Output formats: structured card, human-readable summary, code-only, button-to-run, copy, hide
- Environments: local, cloud computer, GitHub
- Coordination layers: LiteLLM, LangGraph, CrewAI (optional)
- Password stores: Bitwarden (user-specific)
- UI elements: button-to-run, verbosity control
- Handoff procedures: default compact card, skill-specific, multi-step wider card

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

### Principles catalog (starter)
- Positive framing in outputs; negative constraints in gates
- Deterministic gates before any model
- One primary output per harness (wider card only when explicitly chosen)
- Stateless agents; state only in Ledger
- Source of truth updated in the same turn as the decision
- Fallible layers; crawling review for disagreement

### Catalog meta-description (starter)
- Required now: list of entries
- Later: stable global identifier, optional local weights, model-to-task affinity, human-readable label, type-specific fields (skills vs models vs handoffs vs principles)
- Preferred file format: YAML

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
- [ ] Design the **Choice catalog** (models, harnesses, skills, output formats, environments, UI elements, coordination layers, handoff procedures, etc.) as data so preferences are not hardcoded. Currently described in prose; future entries will carry stable identifiers and optional weights. Prefer YAML.
- [ ] Design a **Failure catalog** (drift, hallucination, bloat, model unavailable, infinite loop, missing handoff, and others) as data that deterministic gates consult. The catalog can grow without code changes.
- [ ] Design a **Principles catalog** for durable design principles consulted as data (not agent state).
- [ ] Design a **Catalog meta-description** that defines the required fields for any catalog (now: list of entries; later: stable identifiers, local weights, type-specific fields). Different catalog types may have their own meta-entries.
- [ ] Design the multi-source pipeline: work done outside the trusted harness (Gemini + Google Docs, NotebookLM, GitHub, etc.) can be injected back into the single source of truth once a trusted harness is available, under deterministic checks
- [ ] Begin codifying **Core skills** that every harness inherits (starting with the proposed list above). Orchestrator skills at root inherit core; subagent-specific skills in a `skills/` catalog
- [ ] Add the negative-framing detector as a deterministic gate that runs on projected context and on any proposed skill or output text before commit
- [ ] Add safeguards for common failure modes: model unavailable, max-iteration / infinite-loop protection, and explicit handoff limits
- [ ] Record that a **Coordination layer** (LiteLLM, LangGraph, CrewAI, or equivalent) is an optional catalog entry preferred long-term for usage tracking and routing, not a required dependency
- [ ] Plan agnostic versions of common tooling (local models, GitHub, docs injection, optional coordination layers) so the system can be tested on one user's setup and later run for end users without personal hardcoding
- [ ] (Later) Record the multi-user agnostic requirement in concrete form: core code and defaults contain no personal model, tool, or preference choices; each user has an isolated **User configuration**

## Milestone 1 — Deterministic Ledger + Harness (no LLM)

Goal: a pure synchronous loop can walk a dummy state from INIT to COMPLETE with full crash-recovery replayability. The **Harness** stays deterministic for this milestone. Distinguish **Dev harness** (works on the system) from **Prod harness** (works in the system for end users) in the design even if only the deterministic core is implemented first. The step sequence is driven by the current Ledger entry, not hard-coded.

Files to create (in order):
1. `ledger/schema.json` — canonical state schema
2. `harness/harness.py` — microstep harness that reads state, calls a handler, runs **Deterministic gates**, validates delta, commits
3. `harness/handlers/init.py` — dummy handler
4. `tests/test_replay.py` — crash-recovery test

Exit condition: harness can be killed at any point and resume from the last committed **Ledger** state. All **Deterministic gates** run before any model is involved.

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
- Injection adapters for external sources (Google Docs, NotebookLM, etc.) that pass deterministic checks before updating the source of truth
- Optional **Coordination layer** adapters (LiteLLM, LangGraph, CrewAI, etc.) selected from the catalog
- Agnostic local-model and cloud-tooling paths so the system can be exercised on one developer's hardware and later packaged for end users
- Data files for the Choice catalog, Failure catalog, Principles catalog, and Catalog meta-description with stable identifiers (prefer YAML)

All future files must be listed here before they are created (until Milestone 4). Any new domain term must land in **GLOSSARY.md** in the same PR. The **Harness** may later be realized as either a pure deterministic loop or a tightly-scoped agent whose only job is to drive the next micro-step; the choice is recorded in an ADR when it is made. **Harness** is preferred; runner is acceptable when the context is clearly the loop. **Dev harness** works on the system; **Prod harness** works in the system. Core skills inherited by all; orchestrator skills at root; subagent skills in `skills/` catalog. A skill-writing harness returns text; a later harness performs the repository write. Positive framing and handoff are core skills; negative constraints are deterministic gates. The negative-framing detector runs on projected context and on proposed skill or output text before commit. Catalogs currently live as prose; future catalogs are YAML data files. Principles live in a catalog and are not agent state.
