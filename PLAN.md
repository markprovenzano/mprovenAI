# mprovenAI Plan

Single source of truth for what we build and in what order. Files and directories are created only when a milestone requires them. The **GLOSSARY.md** must be updated in the same commit whenever a new term is introduced or an existing term changes. Architecture changes must be reflected here (or in the successor source of truth) in the same PR.

Every layer (deterministic gates, models, humans) is assumed fallible. The system must contain mechanisms that actively look for disagreement rather than assume agreement. The system is multi-user and agnostic from the start: personal settings belong only to the user who owns them. Selections (output format, model, harness, skill, coordination layer, etc.) are drawn from a **Choice catalog**. Deterministic rules decide first; when the rules leave the choice open, the decision is recorded so future rules can use it. One harness produces one primary output; multiple required actions are routed to distinct downstream harnesses. A skill-writing step returns the skill text; a later step performs any repository write after review gates pass. Every harness inherits **Core skills**. Negative constraints live in deterministic gates. The harness loop is dynamic in step sequence (driven by Ledger state, rules, and the **Failure catalog**) while remaining bounded: agents stay stateless and the harness remains the single driver. A wider card covering more than one step is allowed when explicitly chosen. Every agent produces a **Handoff**. Deterministic-gates-first is a Harness runtime invariant. Output format is selected dynamically from the Choice catalog according to recipient (human vs model) and model constraints (context size, preferred structure). For Milestone 0 the only hard-bound formats in the catalog are `state_of_union_card` (human turns) and `compact_ledger_delta` (machine/handoff turns); context-tier branching is deferred until a second model exists. Anti-drift enforcement is a set of Deterministic gates drawn from the **Tools catalog** and the **Gates catalog**. Agents remain stateless; the Ledger on disk is the only durable state. External reviewers may use GitHub MCP to read/write the repository; future external sources enter only as untrusted payloads that pass deterministic gates. The single 6-step loop covers PR reviews, WebUI turns, and future external inputs. Language in skills, gates, and handoffs stays agnostic and stateless; model names appear only as selectable catalog entries.

## Gate rollout rule

Every new deterministic gate starts scoped to the files and inputs on which it has been tested. Existing source-of-truth files are updated to pass the gate before that gate becomes a required check in CI. Any exception entry requires an exact target identifier, a documented reason explaining why rewording is insufficient, and a matching note recorded in the same change.

## Governance & Quality-Gate Catalog Additions (planned / catalog entries only)

These items are recorded as catalog and plan entries. Full enforcement is deferred until a later milestone requires it. Existing tools (vulture, deptry, ruff) already appear in the Tools catalog and pre-commit configuration; the entries below extend those baselines.

- Supply chain and dependency hygiene: keep deptry in the Tools catalog and record lockfile verification plus dependency vulnerability and license checks as planned catalog entries.
- Code bloat, drift, and complexity gates: keep vulture and ruff in the Tools catalog and record cyclomatic complexity caps, module boundary checks, and strict type checks as planned catalog entries.
- Security and secret scanning: record secret scanning with push protection and static security analysis as planned catalog and gate entries for future CI stages.
- Test integrity and anti-cheating checks: record test coverage thresholds on changed code, protected path review rules for workflows and configurations, and secondary automated review checks as planned catalog entries.

## Revised Core skills (materialized as living files)

Every harness and agent inherits these by default. They are living markdown files under `skills/core/` and are enforced through repository files and deterministic gates rather than hardcoded in Python.

1. Positive framing — `skills/core/positive-framing.md`
2. Scope to projected slice — `skills/core/scope-to-projected-slice.md`
3. One primary output — `skills/core/one-primary-output.md`
4. Glossary compliance — `skills/core/glossary-compliance.md`
5. Source-of-truth alignment — `skills/core/source-of-truth-alignment.md`
6. Surface disagreement — `skills/core/surface-disagreement.md`
7. Compact handoff — `skills/core/compact-handoff.md`

Notes from review: Deterministic-gates-first is a Harness invariant. Core skills live as files under skills/core/ so any harness can load them the same way as subagent skills. Negative-framing detector runs on both projected context and handler output (handoff_summary) before commit. The detector uses word-boundary matching so substrings such as "whenever" stay distinct from the listed term. A shared entry point (`harness/run_gates.py`) runs both the negative-framing detector and the stateful_drift_detector against source-of-truth files for local and CI use.

## External review notes (2026-12-03)

- Dry-run harness is the correct vertical slice.
- Next ordered steps:
  1. [x] Persist Ledger commit to disk (ledger/current.json + load_state()).
  2. [x] Materialize the 7 Core skills as living markdown files under skills/core/.
  3. [x] Wire minimal CI workflow. Shared entry point `harness/run_gates.py` + `.github/workflows/gates.yml`.
  4. [x] Add stateful_drift_detector as a selectable deterministic gate. Scoped initially to PLAN.md, GLOSSARY.md, and skills/core/*.md.
  5. [x] Record governance and quality-gate catalog additions as plan/catalog entries only (implementation deferred).
- Handlers stay on a narrow contract (projected_slice → validated_output_schema).
- Single 6-step loop only. PR reviews, WebUI turns, and future external inputs all enter at the start of a normal micro-step.
- GitHub MCP requires no special Harness plumbing; the repository on disk is already the single source of truth.
- Future external injection adapter implements the untrusted-payload contract and writes only through the normal commit path.
- Load state remains strictly bound to local ledger/ files.
- Negative-framing detector and stateful_drift_detector both run via the shared entry point.

## Immediate next steps (confirmed)

1. [x] Lock the Ledger & State-of-Union Card Schema — schemas created.
2. [x] Build the Dry-Run Harness Loop (Zero-Model Vertical Slice) — harness files created.
3. [x] Persist Ledger commit to disk so a fresh harness reloads from the file alone.
4. [x] Materialize the 7 Core skills as living skill files under skills/core/.
5. [x] Wire minimal CI workflow.
6. [ ] Introduce a Model Capability Catalog & First Live Model Adapter — deferred until the above exist.
7. [x] Add stateful_drift_detector as a catalog entry and implement it as a deterministic gate. Scoped to source-of-truth files; existing files pass with zero exceptions.
8. [x] Record governance and quality-gate catalog additions as plan/catalog entries (implementation deferred).

Safe boundary: hard-bind only `state_of_union_card` and `compact_ledger_delta` in the Choice catalog for now. Defer context-tier branching until a second model with different limits is actually added.

## Anti-drift enforcement strategy (Day 1)

Tools and gates live in catalogs and run as Deterministic gates on every commit / PR.

- Dead code & orphaned files: vulture + deptry.
- Strict module boundaries: import-linter or tach contracts (planned).
- Contract & schema enforcement: pyright (strict) + Pydantic (extra set to reject unknown fields).
- Complexity & bloat: ruff + radon / xenon (planned).
- Automated integration: pyproject.toml + .pre-commit-config.yaml + .github/workflows/gates.yml.
- Negative-framing detector and stateful_drift_detector live in the Gates catalog. Shared entry point runs both on source-of-truth files.
- Supply chain, security/secret, and test-integrity checks are recorded as planned catalog entries.

Recommended layered structure (enforce from Day 1):
- core/ (Ledger, Harness, Deterministic gates)
- skills/ (catalog, including skills/core/ for Core skills)
- projection/ (context projection)
- adapters/ (optional coordination, secrets, model adapters, future external injection)
- Imports from adapters stay outside core. Imports from skills into projection stay behind explicit interfaces.

## Starter catalogs (human-readable for now)

These lists capture what we have gathered so far so they survive the conversation context. They are not yet separate data files. Future catalogs prefer YAML for human readability with machine parseability. Stable identifiers and optional weights come later.

### Choice catalog (starter)
- Models: local (GPU), and any selectable model via coordination layer (names appear only as catalog entries)
- Harnesses: Dev harness, Prod harness
- Skills: Core (the seven above, living files under skills/core/), orchestrator, subagent (skills/ catalog)
- Output formats (hard-bound for Milestone 0): state_of_union_card (human turns), compact_ledger_delta (machine/handoff turns). Deferred: minimal card, full structured payload, structured card, human-readable summary, code-only, button-to-run, copy, hide
- Environments: local, cloud computer, GitHub
- Coordination layers: LiteLLM, LangGraph, CrewAI (optional)
- Password stores / secrets adapters: Bitwarden, OS keyring, others (user-specific, outside public repo)
- UI elements: button-to-run, verbosity control
- Handoff procedures: default compact card, skill-specific, multi-step wider card
- Tools: vulture, deptry, import-linter / tach, pyright, Pydantic, ruff, radon / xenon, pre-commit
- External injection adapters (future): any read-only source that implements the untrusted-payload contract

### Gates catalog (starter)
- negative_framing_detector (word-boundary match on projected context and handler output; also runnable via harness/run_gates.py)
- structural_validator
- stateful_drift_detector (flags phrases that imply persistent agent memory or hard-coded model identities outside catalog entries; runnable via harness/run_gates.py; scoped initially to PLAN.md, GLOSSARY.md, and skills/core/*.md)
- lockfile check (planned)
- vulnerability and license check (planned)
- complexity cap (planned)
- module boundary check (planned)
- strict type check (planned)
- secret scan (planned)
- static security scan (planned)
- test coverage threshold (planned)
- protected path review rule (planned)
- secondary automated review (planned)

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
- Stateful assumption or hard-coded model identity in language
- Secret detected in source
- Dependency vulnerability or license mismatch
- Test coverage below threshold on changed code

### Principles catalog (starter)
- Positive framing in outputs; negative constraints in gates
- Deterministic gates before any model (Harness invariant)
- One primary output per harness (wider card only when explicitly chosen)
- Stateless agents; state only in Ledger (disk)
- Source of truth updated in the same turn as the decision
- Fallible layers; surface disagreement rather than assume agreement
- Output format selected dynamically by recipient and model constraints (hard-bind only two formats in the catalog until second model exists)
- Anti-drift tools and gates run as Deterministic gates on every commit
- Handlers use a narrow contract (projected_slice → validated_output_schema)
- Load state reads only from local ledger/ files; external sources are untrusted inputs
- Single 6-step loop covers all input channels
- Language stays agnostic and stateless; model names appear only as catalog entries
- Gate rollout rule: new gates start scoped to tested files; existing source-of-truth files pass before the gate is required in CI

### Secrets catalog (note)
- User-specific only. Lives outside any public repository.
- Adapters are selectable from the Choice catalog; the secrets themselves stay outside source control.

### Tools catalog (starter)
- vulture (dead code)
- deptry (unused dependencies)
- import-linter or tach (module boundaries) — planned
- pyright strict + Pydantic (extra set to reject unknown fields) (schema enforcement)
- ruff (unused args, McCabe complexity)
- radon / xenon (complexity thresholds) — planned
- pre-commit (integration)
- lockfile verification — planned
- vulnerability and license auditing — planned
- secret scanning with push protection — planned
- static security analysis — planned
- test coverage threshold on changed code — planned

### Catalog meta-description (starter)
- Required now: list of entries
- Later: stable global identifier, optional local weights, model-to-task affinity, human-readable label, type-specific fields
- Preferred file format: YAML
- Secrets catalogs are always user-local and excluded from public repositories
- Output-format entries carry recipient type and constraint tags. For Milestone 0 only two formats are hard-bound in the catalog.
- Tools catalog entries carry the gate they implement and the CI hook that runs them.
- Gates catalog entries are selectable so any harness can run them without hardcoding.
- External injection adapters implement (source_ref, cursor_or_hash) → normalized_untrusted_payload.

## Milestone 0 — Foundations (current)

- [x] Create repository
- [x] Write teaching **GLOSSARY.md**
- [x] Write this plan
- [ ] Add CI that fails if a new *domain* term appears in code or docs that is not defined in **GLOSSARY.md** (ordinary English words are left undefined; the check is a domain-term check)
- [ ] Add CI that fails if any **Agent** prompt contains raw conversation history
- [ ] Add a skill (or CI check) that enforces the single-source-of-truth rule: any change that introduces or alters domain language, architecture, or planned files must update **PLAN.md** / **GLOSSARY.md** (later **docs/architecture.md** + ADRs) in the same commit
- [ ] Add a deterministic gate that detects drift between a proposed update and the current source of truth before the update is accepted
- [ ] Document the mechanism for identifying future ADRs (hard-to-reverse + surprising + real trade-off) and requiring a human gate before they are accepted; enforce via CI that an ADR exists when the rule triggers
- [ ] Discuss and design the disagreeable harness (a harness variant or mode whose job is to actively look for problems with the current plan, code, or gates)
- [ ] Discuss and design the disagreeable crawl (a crawling review process that surfaces potential drift or disagreement even when no single gate has failed)
- [ ] Design the **Choice catalog** as data so preferences are not hardcoded. Currently described in prose; future entries will carry stable identifiers and optional weights. Prefer YAML. Hard-bind only state_of_union_card and compact_ledger_delta in the catalog for now.
- [ ] Design a **Failure catalog** as data that deterministic gates consult. The catalog can grow without code changes.
- [ ] Design a **Principles catalog** for durable design principles consulted as data (not agent state).
- [ ] Design a **Secrets catalog** concept: user-specific credential stores and adapters that live entirely outside any public repository.
- [ ] Design a **Tools catalog** for anti-drift and quality tools that run as Deterministic gates.
- [x] Design a **Gates catalog** that lists selectable deterministic gates so any harness can run them.
- [ ] Design a **Catalog meta-description** that defines the required fields for any catalog.
- [ ] Design the multi-source pipeline: work done outside the trusted harness can be injected back into the single source of truth once a trusted harness is available, under deterministic checks. Future adapters use the untrusted-payload contract.
- [x] Begin codifying **Core skills** that every harness inherits. Materialized as living files in skills/core/.
- [x] Add the negative-framing detector as a deterministic gate that runs on projected context and on handler output before commit (word-boundary matching)
- [x] Add stateful_drift_detector as a catalog entry and implement it as a deterministic gate (scoped to source-of-truth files)
- [x] Record governance and quality-gate catalog additions as plan/catalog entries (implementation deferred)
- [ ] Add safeguards for common failure modes: model unavailable, max-iteration / infinite-loop protection, and explicit handoff limits
- [ ] Record that a **Coordination layer** is an optional catalog entry preferred long-term for usage tracking and routing, not a required dependency
- [ ] Plan agnostic versions of common tooling so the system can be tested on one user's setup and later run for end users without personal hardcoding
- [ ] (Later) Record the multi-user agnostic requirement in concrete form: core code and defaults contain no personal model, tool, or preference choices; each user has an isolated **User configuration**
- [ ] Design output-format selection rules (deterministic first) that choose structure according to recipient and model constraints. Hard-bind only two formats in the catalog until second model exists.
- [x] Lock Ledger & state-of-union card schema
- [x] Build dry-run harness loop with zero-model vertical slice
- [x] Persist Ledger commit to disk — ledger/current.json + load_state()
- [x] Materialize Core skills as living files under skills/core/
- [x] Wire CI for deterministic gates including anti-drift tools — shared entry point + .github/workflows/gates.yml
- [x] Add baseline pyproject.toml and .pre-commit-config.yaml

## Milestone 1 — Deterministic Ledger + Harness (no LLM)

Goal: a pure synchronous loop can walk a dummy state from INIT to COMPLETE with full crash-recovery replayability. The **Harness** stays deterministic for this milestone. Distinguish **Dev harness** (works on the system) from **Prod harness** (works in the system for end users) in the design even if only the deterministic core is implemented first. The step sequence is driven by the current Ledger entry, not hard-coded.

Files to create (in order):
1. `ledger/schema.json` — canonical state schema (created)
2. `harness/harness.py` — microstep harness that reads state, calls a handler, runs **Deterministic gates**, validates delta, commits (created; disk persist done via ledger/current.json; negative-framing detector runs on context and output)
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
- Stale-gate detection and **Crawling review**
- Personal vs end-user product split (core remains fully agnostic; user configurations are isolated)
- Live cost/time estimates
- Skill catalog with ranking and suggestion
- Continual growth of **Deterministic gates** so models only make tiny decisions not yet covered by a gate
- Explicit support for multiple model families so disagreement among them can be used as a signal
- Self-building loop that can propose next concrete changes against the locked rules
- Injection adapters for external sources that implement the untrusted-payload contract
- Optional **Coordination layer** adapters selected from the catalog
- Agnostic local-model and cloud-tooling paths
- Data files for the Choice catalog, Failure catalog, Principles catalog, Tools catalog, Gates catalog, and Catalog meta-description with stable identifiers (prefer YAML)
- User-local Secrets catalog adapters
- Dynamic output-format selection with deterministic gates
- Model capability catalog and first live model adapter
- Full anti-drift and governance suite running in CI (lockfile checks, vulnerability/license auditing, secret scanning, coverage thresholds, protected path review rules, secondary automated review)

All future files must be listed here before they are created (until Milestone 4). Any new domain term must land in **GLOSSARY.md** in the same PR. The **Harness** may later be realized as either a pure deterministic loop or a tightly-scoped agent whose only job is to drive the next micro-step; the choice is recorded in an ADR when it is made. **Harness** is preferred; runner is acceptable when the context is clearly the loop. **Dev harness** works on the system; **Prod harness** works in the system. Core skills inherited by all and live as files under skills/core/; orchestrator skills at root inherit core; subagent skills in `skills/` catalog. A skill-writing harness returns text; a later harness performs the repository write. The seven Core skills are now living files under skills/core/. Deterministic-gates-first is a Harness invariant. Secrets catalogs are user-specific and outside public repositories. Catalogs currently live as prose; future catalogs are YAML data files. Principles live in a catalog and are not agent state. Output format is selected dynamically by recipient and model constraints; for now only state_of_union_card and compact_ledger_delta are hard-bound in the catalog. Agents are stateless; the Ledger on disk is the only durable state. Disk persist is done: ledger/current.json + load_state() in harness/harness.py. Negative-framing detector and stateful_drift_detector both run via the shared entry point on source-of-truth files. Single 6-step loop covers all input channels. Governance and quality-gate items are recorded as catalog entries; full enforcement is deferred. Gate rollout rule remains in force.
