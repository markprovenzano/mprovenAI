# mprovenAI Plan

Single source of truth for what we build and in what order. Files and directories are created only when a milestone requires them. The **GLOSSARY.md** must be updated in the same commit whenever a new term is introduced or an existing term changes. Architecture changes must be reflected here (or in the successor source of truth) in the same PR.

Every layer (deterministic gates, models, humans) is assumed fallible. The system must contain mechanisms that actively look for disagreement rather than assume agreement. The system is multi-user and agnostic from the start: personal settings belong only to the user who owns them. Selections (output format, model, harness, skill, coordination layer, etc.) are drawn from a **Choice catalog**. Deterministic rules decide first; when the rules leave the choice open, the decision is recorded so future rules can use it. One harness produces one primary output; multiple required actions are routed to distinct downstream harnesses. A skill-writing step returns the skill text; a later step performs any repository write after review gates pass. Every harness inherits **Core skills**. Negative constraints live in deterministic gates. The harness loop is dynamic in step sequence (driven by Ledger state, rules, and the **Failure catalog**) while remaining bounded: agents stay stateless and the harness remains the single driver. A wider card covering more than one step is allowed when explicitly chosen. Every agent produces a **Handoff**. Deterministic-gates-first is a Harness runtime invariant. Output format is selected dynamically from the Choice catalog according to recipient (human vs model) and model constraints (context size, preferred structure). For Milestone 0 the only hard-bound formats in the catalog are `state_of_union_card` (human turns) and `compact_ledger_delta` (machine/handoff turns); context-tier branching is deferred until a second model exists. Anti-drift enforcement is a set of Deterministic gates drawn from the **Tools catalog** and the **Gates catalog**. Agents remain stateless; the Ledger on disk is the only durable state. External reviewers may use GitHub MCP to read/write the repository; future external sources enter only as untrusted payloads that pass deterministic gates. The single 6-step loop covers PR reviews, WebUI turns, and future external inputs. Language in skills, gates, and handoffs stays agnostic and stateless; model names appear only as selectable catalog entries.

## Gate rollout rule

Every new deterministic gate starts scoped to the files and inputs on which it has been tested. Existing source-of-truth files are updated to pass the gate before that gate becomes a required check in CI. Any exception entry requires an exact target identifier, a documented reason explaining why rewording is insufficient, and a matching note recorded in the same change.

## README Reflection Loop and Handoff Presence Gate

README reflection loop: a dedicated entry point outside the main 6-step loop reads current milestone status from `PLAN.md` and writes a concise summary into `README.md` on schedule or before merge to `main`. Milestone names are parsed dynamically from `PLAN.md`; none are hardcoded. `README.md` stays a derived summary of `PLAN.md`, while `PLAN.md` remains the single source of truth. No agent in the main loop updates `README.md`.

Handoff presence gate: a deterministic check in `harness/run_gates.py` and in the commit path of `harness/harness.py` verifies that every primary-output delta includes a non-empty `handoff_summary`. The check runs against real deltas produced by the harness and rejects empty or missing summaries. Dummy sample deltas are not used.

Anti-hardcoding gate: a deterministic check flags hardcoded dummy delta literals and hardcoded milestone names in harness files.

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

Notes from review: Deterministic-gates-first is a Harness invariant. Core skills live as files under skills/core/ so any harness can load them the same way as subagent skills. Negative-framing detector runs on both projected context and handler output (handoff_summary) before commit. The detector uses word-boundary matching so substrings such as "whenever" stay distinct from the listed term. A shared entry point (`harness/run_gates.py`) runs the negative-framing detector, the stateful_drift_detector, the handoff presence gate, and the anti-hardcoding gate against source-of-truth files and real deltas for local and CI use.

## External review notes (2026-12-03)

- Dry-run harness is the correct vertical slice.
- Next ordered steps:
  1. [x] Persist Ledger commit to disk (ledger/current.json + load_state()).
  2. [x] Materialize the 7 Core skills as living markdown files under skills/core/.
  3. [x] Wire minimal CI workflow.
  4. [x] Add stateful_drift_detector as a selectable deterministic gate.
  5. [x] Record governance and quality-gate catalog additions as plan/catalog entries only.
  6. [x] Record ADR identification criteria and human-gate rule as plan/catalog entries.
  7. [x] Add README reflection loop (dedicated entry point, dynamic milestone parsing) and handoff presence gate (real deltas).
  8. [x] Record file-relationship catalog as a planned entry.
- Handlers stay on a narrow contract (projected_slice → validated_output_schema).
- Single 6-step loop only. README reflection runs outside that loop.
- Load state remains strictly bound to local ledger/ files.

## Immediate next steps (confirmed)

1. [x] Lock the Ledger & State-of-Union Card Schema.
2. [x] Build the Dry-Run Harness Loop (Zero-Model Vertical Slice).
3. [x] Persist Ledger commit to disk.
4. [x] Materialize the 7 Core skills as living skill files under skills/core/.
5. [x] Wire minimal CI workflow.
6. [ ] Introduce a Model Capability Catalog & First Live Model Adapter — deferred.
7. [x] Add stateful_drift_detector as a catalog entry and implement it as a deterministic gate.
8. [x] Record governance and quality-gate catalog additions as plan/catalog entries.
9. [x] Record ADR identification criteria and human-gate rule as plan/catalog entries.
10. [x] Add README reflection loop (dynamic) and handoff presence gate (real deltas).
11. [x] Record file-relationship catalog as a planned entry.

Safe boundary: hard-bind only `state_of_union_card` and `compact_ledger_delta` in the Choice catalog for now.

## Anti-drift enforcement strategy (Day 1)

Tools and gates live in catalogs and run as Deterministic gates on every commit / PR.

- Dead code & orphaned files: vulture + deptry.
- Strict module boundaries: import-linter or tach contracts (planned).
- Contract & schema enforcement: pyright (strict) + Pydantic (extra set to reject unknown fields).
- Complexity & bloat: ruff + radon / xenon (planned).
- Automated integration: pyproject.toml + .pre-commit-config.yaml + .github/workflows/gates.yml.
- Negative-framing detector, stateful_drift_detector, handoff presence gate, and anti-hardcoding gate live in the Gates catalog.
- README reflection runs as a dedicated entry point outside the main loop and parses milestone status dynamically.
- File-relationship catalog is recorded as a planned entry so future reflection targets are data, not code.
- Supply chain, security/secret, and test-integrity checks are recorded as planned catalog entries.

Recommended layered structure (enforce from Day 1):
- core/ (Ledger, Harness, Deterministic gates)
- skills/ (catalog, including skills/core/ for Core skills)
- projection/ (context projection)
- adapters/ (optional coordination, secrets, model adapters, future external injection)
- Imports from adapters stay outside core. Imports from skills into projection stay behind explicit interfaces.

## Starter catalogs (human-readable for now)

### Choice catalog (starter)
- Models: local (GPU), and any selectable model via coordination layer (names appear only as catalog entries)
- Harnesses: Dev harness, Prod harness
- Skills: Core (the seven above, living files under skills/core/), orchestrator, subagent (skills/ catalog)
- Output formats (hard-bound for Milestone 0): state_of_union_card, compact_ledger_delta
- Environments: local, cloud computer, GitHub
- Coordination layers: LiteLLM, LangGraph, CrewAI (optional)
- Password stores / secrets adapters: Bitwarden, OS keyring, others (user-specific, outside public repo)
- Tools: vulture, deptry, import-linter / tach, pyright, Pydantic, ruff, radon / xenon, pre-commit

### Gates catalog (starter)
- negative_framing_detector
- structural_validator
- stateful_drift_detector
- handoff presence gate
- anti-hardcoding gate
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
- ADR presence check (planned, Milestone 4)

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
- Output format mismatch
- Dead code or unused dependency
- Import boundary violation
- Schema extra field
- Complexity threshold exceeded
- External payload bypassed gates
- Stateful assumption or hard-coded model identity in language
- Secret detected in source
- Dependency vulnerability or license mismatch
- Test coverage below threshold on changed code
- ADR criteria met without a corresponding ADR
- Hardcoded dummy delta or milestone name in harness code
- Related file not reviewed after a change

### Principles catalog (starter)
- Positive framing in outputs; negative constraints in gates
- Deterministic gates before any model (Harness invariant)
- One primary output per harness
- Stateless agents; state only in Ledger (disk)
- Source of truth updated in the same turn as the decision
- Fallible layers; surface disagreement
- Language stays agnostic and stateless; model names appear only as catalog entries
- Gate rollout rule: new gates start scoped to tested files; existing source-of-truth files pass before the gate is required in CI
- ADR human gate: explicit human approval is required before a proposed ADR becomes accepted
- README.md is a derived summary of PLAN.md; the dedicated reflection loop is the only writer
- File relationships live in a catalog so reflection targets are data, not hardcoded links

### Tools catalog (starter)
- vulture (dead code)
- deptry (unused dependencies)
- import-linter or tach (module boundaries) — planned
- pyright strict + Pydantic (schema enforcement)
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
- Later: stable global identifier, optional local weights
- Preferred file format: YAML
- Secrets catalogs are always user-local and excluded from public repositories
- Gates catalog entries are selectable so any harness can run them without hardcoding
- File-relationship catalog entries list a file and the related files that must be re-checked when it changes

## Milestone 0 — Foundations (current)

- [x] Create repository
- [x] Write teaching **GLOSSARY.md**
- [x] Write this plan
- [ ] Add CI that fails if a new *domain* term appears in code or docs that is not defined in **GLOSSARY.md** (ordinary English words are left undefined; the check is a domain-term check)
- [ ] Add CI that fails if any **Agent** prompt contains raw conversation history
- [ ] Add a skill (or CI check) that enforces the single-source-of-truth rule: any change that introduces or alters domain language, architecture, or planned files must update **PLAN.md** / **GLOSSARY.md** (later **docs/architecture.md** + ADRs) in the same commit
- [ ] Add a deterministic gate that detects drift between a proposed update and the current source of truth before the update is accepted
- [x] Document the mechanism for identifying future ADRs (hard-to-reverse impact + surprising behavior or scope + real trade-off) and requiring a human gate before they are accepted; CI enforcement stays in Milestone 4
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
- [x] Record ADR identification criteria and human-gate rule as plan/catalog entries
- [x] Add README reflection loop (dynamic milestone parsing) and handoff presence gate (real deltas)
- [x] Record file-relationship catalog as a planned entry
- [ ] Implement the file-relationship catalog as data and wire the reflection loop to consult it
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
2. `harness/harness.py` — microstep harness that reads state, calls a handler, runs **Deterministic gates**, validates delta, commits (created; disk persist done via ledger/current.json; negative-framing detector runs on context and output; handoff presence checked before commit)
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

This file becomes a short pointer. CI enforces that architecture changes update the new source of truth. Human gate required for any new ADR. Automated CI enforcement that an ADR exists when the identification criteria are met is added here.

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
- Data files for the Choice catalog, Failure catalog, Principles catalog, Tools catalog, Gates catalog, File-relationship catalog, and Catalog meta-description with stable identifiers (prefer YAML)
- User-local Secrets catalog adapters
- Dynamic output-format selection with deterministic gates
- Model capability catalog and first live model adapter
- Full anti-drift and governance suite running in CI

All future files must be listed here before they are created (until Milestone 4). Any new domain term must land in **GLOSSARY.md** in the same PR. Agents are stateless; the Ledger on disk is the only durable state. Language stays agnostic and stateless. README reflection is a dedicated entry point outside the main loop that parses milestone status dynamically; README.md is a derived summary of PLAN.md. Handoff presence is enforced on real deltas in the main loop. File relationships will live in a catalog so reflection targets stay data. docs/adr/ stays in Milestone 2; ADR CI enforcement stays in Milestone 4. Gate rollout rule remains in force.
