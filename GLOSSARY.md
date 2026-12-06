# mprovenAI

A system that puts multi-agent capabilities in the hands of non-technical users. Agents remain completely stateless; the only durable state lives in an external ledger that is the single source of truth. Every layer (deterministic gates, models, humans) is assumed fallible; the system crawls for inconsistencies. The system is multi-user and agnostic: each user has their own configuration; personal model, tool, and setting choices stay outside core code.

## Language

**Agent**:
A single invocation of a model that receives a complete prompt and returns a complete response. It holds no memory of previous calls.

**Stateless agent**:
An **Agent** that holds no mutable state between invocations. Any information it needs must be passed in the prompt for that call.

**Ledger**:
The single source of truth (database or versioned file) that records current phase, open questions, artifacts, attempt counts, and audit log. Only the **Harness** (or a tightly controlled adapter) writes to it.

**Harness**:
The software layer around the model that drives one micro-step: loads the current **Ledger** state, projects a minimal context, invokes at most one **Agent** (or a pure handler), runs all **Deterministic gates**, validates the proposed delta, and commits. Preferred industry-standard term (Agent = Model + Harness). Runner is acceptable when the context is clearly the loop itself. It may be implemented as pure deterministic code or as a tightly-scoped agent whose only job is this drive loop; the choice is recorded in an ADR. The sequence of steps is driven by the current Ledger entry and deterministic rules, while the harness itself remains the fixed driver. A capable model may be given a wider card that covers more than one step when explicitly chosen; the default remains one primary output.

**Dev harness**:
A harness variant used by developers and trusted models to work *on* the system itself (updating the plan, gates, skills, source of truth). Distinct from the **Prod harness** that end users interact with.

**Prod harness**:
A harness variant that end users interact with. It operates strictly *in* the system under the rules and gates established by the **Dev harness**. Non-technical users interact with the Prod harness only.

**User configuration**:
Per-user settings (preferred models, tools, password stores, coordination layers, weights, budgets, output format preferences, etc.) that are completely isolated. The system ships with core defaults only; each end user supplies or selects their own.

**Core skill**:
A skill that every harness and agent inherits by default. Current list: Positive framing, Scope to projected slice, One primary output, Glossary compliance, Source-of-truth alignment, Surface disagreement, Compact handoff. Core skills live under skills/core/ so they are always available.

**Skill**:
A versioned, isolated contract (usually markdown) that tells an **Agent** how to perform one kind of step, plus its exit conditions. Core skills are inherited by all. Orchestrator skills live at the repository root and inherit core skills. Subagent-specific skills live in a `skills/` directory that functions as a catalog; a harness loads only the additional skills relevant to its current role.

**Handoff**:
A compact, self-contained document or structured card that an agent produces so a fresh agent can continue the work without conversation history. Every agent produces a handoff as part of its exit conditions. Specific handoff procedures (format, required fields, next skills) live in a catalog and are selected according to the current inputs, outputs, and harness.

**Multi-source pipeline check**:
A deterministic check in `harness/run_gates.py` that flags a multi-source payload lacking required source fields or a contiguous order sequence. The check returns True on hit and adds zero new architecture layers.

**Disagreeable crawl check**:
A deterministic check in `harness/run_gates.py` that flags a fetched or crawled source input lacking required trust markers (`source_url`, `fetched_at`, `content_hash`). The check returns True on hit and adds zero new architecture layers.

**Disagreeable harness check**:
A deterministic check in `harness/run_gates.py` that flags a candidate claim or output lacking an adversarial challenge marker. The check returns True on hit and adds zero new architecture layers.

**Agnostic tooling check**:
A deterministic check in `harness/run_gates.py` that validates a tooling selection against the language-agnostic contracts recorded in the **Tools catalog**. A valid selection names a known contract and a listed implementation, keeping concrete tools replaceable.

**Multi-user agnostic check**:
A deterministic check in `harness/run_gates.py` that validates a configuration payload remains tenant-neutral: it carries an owner identifier and keeps personal setting keys absent from shared context. The requirement is recorded as the `multi_user_agnostic` entry in the Principles catalog.

**Output-format selection check**:
A deterministic check in `harness/run_gates.py` that validates an output-format selection against the hard-bound entries in `catalogs/output_formats.json`: `state_of_union_card` for a human recipient and `compact_ledger_delta` for a machine recipient. It flags a recipient/format mismatch or a missing required format field.

**Failure-mode safeguard check**:
A deterministic check in `harness/run_gates.py` that flags common failure-mode risks drawn from the **Failure catalog** (missing handoff summary, source-of-truth mismatch on a domain change, raw conversation-history keys, or negative-framing markers).

**Handoff presence gate**:
A deterministic check in `harness/run_gates.py` verifying that every primary-output delta carries a non-empty `handoff_summary`.

**README reflection loop**:
A dedicated entry point or scheduled/on-merge routine outside the main **Harness** loop that reads milestone status from `PLAN.md` and writes a concise summary into `README.md` as a derived view of the source of truth. No agent in the main loop updates `README.md`.

**Domain-term check**:
A deterministic check in `harness/run_gates.py` verifying that newly introduced domain terms (bolded headers) in target files have a matching definition in `GLOSSARY.md`. Ordinary English words, file names, and catalog section names are left undefined. Terms defined in the same change count as defined.

**Context projection**:
A pure function that, given the **Ledger** and the name of the current microstep, builds the exact minimal prompt the **Agent** is allowed to see. Conversation history stays outside the projected prompt.

**Deterministic gate**:
A zero-token check (schema validator, linter, type checker, unit test, AST rule, glossary-compliance check, source-of-truth drift check, negative-framing detector, etc.) that runs on every candidate output before any model gate and before the result can affect the **Ledger**. Gates are themselves assumed fallible and are kept in sync with the source of truth; stale or disagreeing gates are surfaced for review. Negative constraints live here rather than in prompts. The negative-framing detector runs on both projected context and any proposed skill or output text before a commit. Gates consult the **Failure catalog** for known failure patterns. Deterministic-gates-first is a Harness runtime invariant, not an agent skill. Anti-drift tools (vulture, deptry, import-linter, pyright, ruff, etc.) are Deterministic gates.

**ADR (Architecture Decision Record)**:
A short, dated document capturing one hard-to-reverse decision, the alternatives considered, and the reason for the choice. A harness or agent may draft candidate ADR text. Explicit human approval is required before a proposed ADR becomes accepted. Creating the docs/adr/ directory stays in Milestone 2. Automated CI enforcement that an ADR exists when the criteria are met stays in Milestone 4. ADRs themselves can be superseded when later evidence shows they were wrong.

**ADR trigger criteria**:
The three-part condition that identifies a decision requiring an ADR: hard-to-reverse impact across modules or workflows, surprising behavior or scope, and a real trade-off across alternatives.

**ADR human gate**:
The requirement that a human approve a proposed ADR before it becomes accepted. A harness or agent may draft the candidate text; acceptance requires explicit human approval.

**Lockfile check**:
A deterministic verification step confirming declared dependencies match locked dependency versions.

**Vulnerability and license check**:
A deterministic or automated check confirming dependencies match approved open-source licenses and known security advisories.

**Complexity cap**:
A deterministic threshold limiting function or module structural complexity.

**Module boundary check**:
A deterministic check verifying imports stay within approved package boundaries.

**Strict type check**:
A static type check verifying type annotations and contracts across code modules.

**Secret scan**:
A deterministic check detecting credentials or secrets before repository commits or pushes.

**Secret validity and metadata check**:
A planned check that verifies whether a detected credential is still active and surfaces metadata to prioritize critical leaks.

**Static security scan**:
A deterministic code check identifying unsafe patterns or input-validation gaps.

**Software composition analysis**:
A planned check that flags vulnerable open-source packages and restrictive licenses in dependencies.

**Container and IaC scan**:
A planned check that inspects Dockerfiles, Terraform, and Kubernetes manifests for misconfigurations and privilege escalations.

**Test coverage threshold**:
A deterministic check verifying minimum test coverage on added or modified code.

**Unit and integration test suite**:
A planned suite of fast isolated tests and service-level integration tests that run on every pull request.

**End-to-end and smoke test**:
A planned check that validates critical user flows or multi-component pipelines in an ephemeral environment before merge.

**Build and artifact verification**:
A planned check confirming binaries, wheels, or container images compile cleanly without broken imports.

**Protected path review rule**:
A review rule requiring designated owner approval for changes to workflows, configurations, or test suites.

**Signed commit check**:
A planned check requiring cryptographic commit signatures and an up-to-date branch before merge.

**Linear history and PR metadata check**:
A planned check enforcing squash-or-rebase merges, conventional commit titles, and linked issue references.

**Deployment environment gate**:
A planned gate requiring manual approval or passing post-deploy health checks before promotion from staging to production.

**Secondary automated review**:
An additional automated review check evaluating logical alignment and test completeness alongside deterministic gates.

**Structured card**:
A schema-validated, minimal payload (JSON or equivalent) presented to a model or human instead of a long open prompt. Used when a deterministic rule or user preference selects it. Output format is chosen from a configurable list rather than a fixed preference.

**Choice catalog**:
The historical umbrella concept for selectable options (models, harnesses, skills, output formats, routers, tools, and failure rules) that has now evolved into dedicated schema-validated granular catalogs under `catalogs/` (`output_formats.json`, `models.json`, `harnesses.json`, `routers.json`, `skills.json`, `tools.json`, `gates.json`, `failures.json`, `resilience.json`). Legacy `catalogs/choice.json` is dismantled in Milestone 4 Step 4.

**Output formats catalog**:
The structured catalog of recipient-bound output formats (`state_of_union_card` for humans, `compact_ledger_delta` for machines), schema references, and parser rules stored in `catalogs/output_formats.json` and validated by `catalogs/schemas/output_formats.json`.

**Skills catalog**:
The structured catalog of living **Core skills** and step **Skills** stored in `catalogs/skills.json` and validated by `catalogs/schemas/skills.json`, consulted dynamically by `harness/skills.py` to resolve contract file paths and step bindings.

**Failure catalog**:
A growing list of known failure conditions (drift, hallucination, bloat, model unavailable, max iterations exceeded, missing handoff, source-of-truth mismatch, raw conversation history, negative framing, etc.) stored as structured data in `catalogs/failures.json` and validated by `catalogs/schemas/failures.json` so **Deterministic gates** evaluate active rules and recovery actions dynamically.

**Secrets catalog**:
A user-specific catalog of credential stores and secret references (Bitwarden, OS keyring, and others). Lives entirely outside any public repository. The core system references only abstract metadata in `catalogs/secrets.json`; actual secrets stay outside source of truth files.

**Tools catalog**:
The set of deterministic anti-drift, quality, contract, observability, and orchestration tools (`ruff`, `mypy`, `vulture`, `deptry`, `pre-commit`, `pyright`, `pydantic`, etc.) stored as structured data in `catalogs/tools.json` and validated by `catalogs/schemas/tools.json` so new tools and agnostic contracts can be added without code changes.

**Gates catalog**:
The structured catalog of active and planned **Deterministic gates** stored in `catalogs/gates.json` and validated by `catalogs/schemas/gates.json`, defining each check's execution type, blocking behavior, target scope, command template, failure action, and retry ceiling.

**Models catalog**:
The structured catalog of provider-agnostic model capability profiles, endpoints, fallback chains, rate ceilings, and sampling bounds stored in `catalogs/models.json` and validated by `catalogs/schemas/models.json`.

**Harnesses catalog**:
The structured catalog of harness execution variants (`dev`, `prod`, `ci_review`), dynamic `execution_stages`, environments, isolation bounds, loop ceilings, and human approval gates stored in `catalogs/harnesses.json` and validated by `catalogs/schemas/harnesses.json`.

**Routers catalog**:
The structured catalog of deterministic-rules-first routers, optional **Coordination layer** proxies, fallback targets, tie-breakers, and audit controls stored in `catalogs/routers.json` and validated by `catalogs/schemas/routers.json`.

**Resilience catalog**:
The structured catalog of retry triggers, escalation sequences, error trace projection rules, and sampling adjustments stored in `catalogs/resilience.json` and validated by `catalogs/schemas/resilience.json`.

**Catalog meta-description**:
The description of how catalogs themselves are structured (required fields now, optional identifiers and weights later). Lives alongside the catalogs so the design of the catalog can evolve without changing code. Different catalog types (skills, models, handoffs, principles, secrets, tools, output formats) may have their own meta-entries.

**Principles catalog**:
A growing list of durable design principles (positive framing, one-output-per-harness, deterministic-gates-first, etc.) that can be consulted like other catalogs. Principles are data, not agent state. Updates to the principles catalog follow the same review loop as other source-of-truth changes.

**Coordination layer**:
An optional external system (for example LiteLLM, LangGraph, or CrewAI) that the **Harness** may call for model routing, usage tracking, budget enforcement, or multi-step graphs. It is an entry in the **Routers catalog** (`catalogs/routers.json`), rather than a hardcoded dependency. The core system remains usable without any particular coordination layer; long-term preference is to run one when available for observability.

**Council**:
Running the same projected context against N models in parallel, then reducing their outputs with a deterministic rule. Used only after **Deterministic gates** have passed and only for high-leverage steps. Council members are assumed fallible; disagreement is expected and resolved by the reduction rule or escalated.

**High-stakes domain**:
A task the system has marked (via keyword list, skill, or user label) as requiring extra confirmation or heavier compute.

**Crawling review**:
A background or on-change process that continuously looks for inconsistencies between the **Ledger**, **Deterministic gates**, source-of-truth documents, and recent model outputs. It surfaces candidates for human or multi-model review rather than auto-applying changes.

## Relationships

- A **Harness** owns the step-by-step advance of the **Ledger** and invokes **Stateless agents** only when a gap cannot be crossed by existing **Deterministic gates**.
- Every harness inherits **Core skills**. Orchestrator skills inherit core skills; subagent skills are loaded selectively from the catalog.
- Output format and other selections are drawn from granular catalogs under `catalogs/` (replacing the historical **Choice catalog**).
- Every **Agent** invocation is driven by a **Skill** and receives only the output of a **Context projection**. Every agent produces a **Handoff**.
- All **Deterministic gates** run before any model-based review.
- **User configuration** is isolated per user; the core system remains agnostic.
- **Dev harness** works on the system; **Prod harness** works in the system for end users.
- One harness produces one primary output.
- A **Coordination layer** is selected from the **Routers catalog** and remains optional for the core loop.
- Principles live in a **Principles catalog** and are consulted as data.
- Secrets and API keys live only in a user-specific **Secrets catalog** outside any public repository.
- Anti-drift and governance checks are recorded as catalog entries and become required Deterministic gates when a later milestone activates them.
- An **ADR** is created when the **ADR trigger criteria** are met. A harness or agent may draft the text; the **ADR human gate** requires explicit human approval before acceptance. Creating docs/adr/ stays in Milestone 2; CI enforcement stays in Milestone 4.
- The **README reflection loop** runs outside the main **Harness** loop and is the only writer of `README.md`. `README.md` is a derived summary of `PLAN.md`.
- The **Handoff presence gate** runs inside the main loop via `harness/run_gates.py`.
- The **Domain-term check** runs inside `harness/run_gates.py` and flags bolded domain terms that lack a matching definition in `GLOSSARY.md`. Ordinary English words stay undefined.
- Security, supply-chain, test-integrity, branch-hygiene, and deployment-gate checks are recorded as planned catalog entries and become required when a later milestone activates them.

## Flagged ambiguities

- "Stateless system" was previously used to mean the entire product. Resolved: only the **Agents** are stateless; the **Harness** and **Ledger** hold state.
- **Harness** is the preferred term. Runner remains acceptable when referring specifically to the loop.
- Glossary compliance checks only domain terms that are being introduced as project-specific concepts; ordinary English words are left undefined.
- Positive framing is a core skill. Negative constraints are expressed as deterministic gates.
- Starter catalogs live as JSON data files under `catalogs/` (matching `catalogs/meta.json`), and remaining planned catalogs move from prose into `catalogs/*.json` with stable identifiers as milestones require them.
- README reflection loop and Handoff presence gate are defined here and recorded as plan entries in PLAN.md. README.md is a derived view; PLAN.md remains the source of truth.
- Domain-term check is defined here and runs in harness/run_gates.py.
- Security, quality, and governance checks are defined here and recorded as planned catalog entries in PLAN.md.

**Same-commit source-of-truth check**
A deterministic check that flags a change introducing a new domain term or planned file when PLAN.md or GLOSSARY.md is not updated in the same change.

**Enterprise guardrail**
A planned deterministic or operational control that wraps agent behavior for security, reliability, observability, quality, or deployment. Implementation is deferred; open-source tools are preferred.

**File-relationship catalog**
A data file listing source files and the related targets that are candidates for reflection or review when the source changes. The reflection loop reads this catalog; relationships are not hardcoded in code.

**PR metadata check**
A deterministic check that flags a pull request title that is generic or a description that is missing a required section from the repository template.

**Templates catalog**
A data file listing structured templates for planning, execution, review, and operations. The pull request template is active; remaining entries are planned.

**Projected prompt history check**
A deterministic check that flags a projected agent prompt payload containing raw conversation history keys or text instead of a ledger-projected slice.

**Catalog-backed roadmap**
A planned shift where open work lives in catalogs with priority scores, and the harness iterates the highest-priority open item. Milestones group related tools, checks, and catalog entries.

**Prioritization**
Ordering open items by compounding value so high-compound work (gates, catalogs, source of truth) precedes lower-compound work. Simple design-to-data items may be combined in one change.

**Handoff check**
A deterministic check that flags a handoff document missing a required section or cold-start marker.

**Gate ratchet check**
A deterministic check in `harness/gates.py` (invoked via `harness/run_gates.py`) that validates a gap-crossing review record when a model crosses a gap beyond current **Deterministic gates**. A valid record captures `gap_description`, `decision` (`promote_to_gate` or `keep_model_only`), an affirmative stateless `rationale`, and when promoting to a gate, `target_gate` and `scope_files` aligned with the gate rollout rule.
