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
  4. [x] Add stateful_drift_detector as a selectable deterministic gate.
  5. [x] Record governance and quality-gate catalog additions (supply chain, complexity/boundaries, security/secret scanning, test integrity) as plan/catalog entries only.
- Handlers stay on a narrow contract (projected_slice → validated_output_schema).
- Single 6-step loop only.
- Load state remains strictly bound to local ledger/ files.
- Negative-framing detector and stateful_drift_detector both run via the shared entry point.

## Immediate next steps (confirmed)

1. [x] Lock the Ledger & State-of-Union Card Schema.
2. [x] Build the Dry-Run Harness Loop (Zero-Model Vertical Slice).
3. [x] Persist Ledger commit to disk.
4. [x] Materialize the 7 Core skills as living skill files under skills/core/.
5. [x] Wire minimal CI workflow.
6. [ ] Introduce a Model Capability Catalog & First Live Model Adapter — deferred.
7. [x] Add stateful_drift_detector as a catalog entry and implement it as a deterministic gate.
8. [x] Record governance and quality-gate catalog additions as plan/catalog entries (implementation deferred).

Safe boundary: hard-bind only `state_of_union_card` and `compact_ledger_delta` in the Choice catalog for now.

## Anti-drift enforcement strategy (Day 1)

Tools and gates live in catalogs and run as Deterministic gates on every commit / PR.

- Dead code & orphaned files: vulture + deptry.
- Strict module boundaries: import-linter or tach contracts (planned).
- Contract & schema enforcement: pyright (strict) + Pydantic (extra set to reject unknown fields).
- Complexity & bloat: ruff + radon / xenon (planned).
- Automated integration: pyproject.toml + .pre-commit-config.yaml + .github/workflows/gates.yml.
- Negative-framing detector and stateful_drift_detector live in the Gates catalog.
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
- External injection adapters (future)

### Gates catalog (starter)
- negative_framing_detector
- structural_validator
- stateful_drift_detector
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

### Principles catalog (starter)
- Positive framing in outputs; negative constraints in gates
- Deterministic gates before any model (Harness invariant)
- One primary output per harness
- Stateless agents; state only in Ledger (disk)
- Source of truth updated in the same turn as the decision
- Fallible layers; surface disagreement
- Language stays agnostic and stateless; model names appear only as catalog entries
- Gate rollout rule: new gates start scoped to tested files; existing source-of-truth files pass before the gate is required in CI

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

## Milestone 0 — Foundations (current)

- [x] Create repository
- [x] Write teaching **GLOSSARY.md**
- [x] Write this plan
- [x] Materialize Core skills as living files under skills/core/
- [x] Persist Ledger commit to disk
- [x] Wire CI for deterministic gates
- [x] Add stateful_drift_detector
- [x] Record governance and quality-gate catalog additions as plan/catalog entries
- [ ] Introduce a Model Capability Catalog & First Live Model Adapter
- [ ] Implement deferred governance gates (lockfile, vulnerability/license, secret scan, coverage threshold, etc.) when a later milestone requires them

## Later milestones

- Multi-model Council
- Human escalation when a Deterministic gate becomes a true blocker
- Stale-gate detection and Crawling review
- Personal vs end-user product split
- Live cost/time estimates
- Skill catalog with ranking and suggestion
- Continual growth of Deterministic gates
- Injection adapters for external sources
- Optional Coordination layer adapters
- Data files for catalogs (prefer YAML)
- Full anti-drift and governance suite running in CI

All future files must be listed here before they are created (until Milestone 4). Any new domain term must land in **GLOSSARY.md** in the same PR. Agents are stateless; the Ledger on disk is the only durable state. Language stays agnostic and stateless. Governance and quality-gate items are recorded as catalog entries; full enforcement is deferred. Gate rollout rule remains in force.
