# mprovenAI

A system that puts multi-agent capabilities in the hands of non-technical users. Agents remain completely stateless; the only durable state lives in an external ledger that is the single source of truth. Every layer (deterministic gates, models, humans) is assumed fallible; the system crawls for inconsistencies. The system is multi-user and agnostic: each user has their own configuration; no personal model, tool, or setting choices are hardcoded.

## Language

**Agent**:
A single invocation of a model that receives a complete prompt and returns a complete response. It holds no memory of previous calls.

**Stateless agent**:
An **Agent** that holds no mutable state between invocations. Any information it needs must be passed in the prompt for that call.

**Ledger**:
The single source of truth (database or versioned file) that records current phase, open questions, artifacts, attempt counts, and audit log. Only the **Harness** (or a tightly controlled adapter) writes to it.

**Harness**:
The software layer around the model that drives one micro-step: loads the current **Ledger** state, projects a minimal context, invokes at most one **Agent** (or a pure handler), runs all **Deterministic gates**, validates the proposed delta, and commits. Preferred industry-standard term (Agent = Model + Harness). Runner is acceptable when the context is clearly the loop itself. It may be implemented as pure deterministic code or as a tightly-scoped agent whose only job is this drive loop; the choice is recorded in an ADR. The sequence of steps is driven by the current Ledger entry and deterministic rules, not hard-coded, while the harness itself remains the fixed driver. A capable model may be given a wider card that covers more than one step when explicitly chosen; the default remains one primary output.

**Dev harness**:
A harness variant used by developers and trusted models to work *on* the system itself (updating the plan, gates, skills, source of truth). Distinct from the **Prod harness** that end users interact with.

**Prod harness**:
A harness variant that end users interact with. It operates strictly *in* the system under the rules and gates established by the **Dev harness**. Non-technical users do not see or choose between them.

**User configuration**:
Per-user settings (preferred models, tools, password stores, coordination layers, weights, budgets, output format preferences, etc.) that are completely isolated. The system ships with no hardcoded personal choices; each end user supplies or selects their own.

**Core skill**:
A skill that every harness and agent inherits by default. Current proposed list (open for further iteration): Positive framing, Scope to projected slice, One primary output, Glossary compliance, Source-of-truth alignment, Surface disagreement, Compact handoff. Core skills live at the repository root or in a clearly marked core location so they are always available without selective loading.

**Skill**:
A versioned, isolated contract (usually markdown) that tells an **Agent** how to perform one kind of step, plus its exit conditions. Core skills are inherited by all. Orchestrator skills live at the repository root and inherit core skills. Subagent-specific skills live in a `skills/` directory that functions as a catalog; a harness loads only the additional skills relevant to its current role.

**Handoff**:
A compact, self-contained document or structured card that an agent produces so a fresh agent can continue the work without conversation history. Every agent produces a handoff as part of its exit conditions. Specific handoff procedures (format, required fields, next skills) live in a catalog and are selected according to the current inputs, outputs, and harness.

**Context projection**:
A pure function that, given the **Ledger** and the name of the current microstep, builds the exact minimal prompt the **Agent** is allowed to see. No conversation history is ever passed.

**Deterministic gate**:
A zero-token check (schema validator, linter, type checker, unit test, AST rule, glossary-compliance check, source-of-truth drift check, negative-framing detector, etc.) that runs on every candidate output before any model gate and before the result can affect the **Ledger**. Gates are themselves assumed fallible and are kept in sync with the source of truth; stale or disagreeing gates are surfaced for review. Negative constraints live here rather than in prompts. The negative-framing detector runs on both projected context and any proposed skill or output text before a commit. Gates consult the **Failure catalog** for known failure patterns. Deterministic-gates-first is a Harness runtime invariant, not an agent skill. Anti-drift tools (vulture, deptry, import-linter, pyright, ruff, etc.) are Deterministic gates.

**Structured card**:
A schema-validated, minimal payload (JSON or equivalent) presented to a model or human instead of a long open prompt. Used when a deterministic rule or user preference selects it. Output format is chosen from a configurable list rather than a fixed preference.

**Choice catalog**:
The set of selectable options the system knows about (models, harnesses, skills, output formats, environments, UI elements, password stores, coordination layers, handoff procedures, tools, etc.). Stored as data so new options can be added without code changes. Deterministic rules consult the catalog first; when the rules do not decide, a model or human selects and the choice is recorded. Currently described in prose in this glossary and PLAN.md; future entries will carry stable identifiers and optional weights. Preferred format is YAML for human readability with machine parseability. For Milestone 0 the only hard-bound output formats are state_of_union_card and compact_ledger_delta.

**Failure catalog**:
A growing list of known failure conditions (drift, hallucination, bloat, model unavailable, infinite loop, etc.) that deterministic gates consult. New failure patterns can be added as data. Currently not yet a separate file; the concept is recorded here so gates can reference it.

**Secrets catalog**:
A user-specific catalog of credential stores and secret references (Bitwarden, OS keyring, and others). Lives entirely outside any public repository. The core system knows only that a secrets adapter may be selected from the Choice catalog; the actual secrets never appear in source of truth files.

**Tools catalog**:
The set of deterministic anti-drift and quality tools (vulture, deptry, import-linter / tach, pyright, Pydantic, ruff, radon / xenon, pre-commit, etc.) that run as Deterministic gates. Stored as data so new tools can be added without code changes.

**Catalog meta-description**:
The description of how catalogs themselves are structured (required fields now, optional identifiers and weights later). Lives alongside the catalogs so the design of the catalog can evolve without changing code. Different catalog types (skills, models, handoffs, principles, secrets, tools, output formats) may have their own meta-entries.

**Principles catalog**:
A growing list of durable design principles (positive framing, one-output-per-harness, deterministic-gates-first, etc.) that can be consulted like other catalogs. Principles are data, not agent state. Updates to the principles catalog follow the same review loop as other source-of-truth changes.

**Coordination layer**:
An optional external system (for example LiteLLM, LangGraph, or CrewAI) that the **Harness** may call for model routing, usage tracking, budget enforcement, or multi-step graphs. It is an entry in the **Choice catalog**, not a hardcoded dependency. The core system remains usable without any particular coordination layer; long-term preference is to run one when available for observability.

**Council**:
Running the same projected context against N models in parallel, then reducing their outputs with a deterministic rule. Used only after **Deterministic gates** have passed and only for high-leverage steps. Council members are assumed fallible; disagreement is expected and resolved by the reduction rule or escalated.

**ADR (Architecture Decision Record)**:
A short, dated document capturing one hard-to-reverse decision, the alternatives considered, and the reason for the choice. Creation of a new ADR requires a human gate; CI enforces that the ADR exists when the identification rule triggers. ADRs themselves can be superseded when later evidence shows they were wrong.

**High-stakes domain**:
A task the system has marked (via keyword list, skill, or user label) as requiring extra confirmation or heavier compute.

**Crawling review**:
A background or on-change process that continuously looks for inconsistencies between the **Ledger**, **Deterministic gates**, source-of-truth documents, and recent model outputs. It surfaces candidates for human or multi-model review rather than auto-applying changes.

## Relationships

- A **Harness** owns the step-by-step advance of the **Ledger** and invokes **Stateless agents** only when a gap cannot be crossed by existing **Deterministic gates**.
- Every harness inherits **Core skills** (current proposed list: Positive framing, Scope to projected slice, One primary output, Glossary compliance, Source-of-truth alignment, Surface disagreement, Compact handoff). Orchestrator skills inherit core skills; subagent skills are loaded selectively from the catalog.
- Output format and other selections are drawn from the **Choice catalog**. Deterministic rules decide first; when they do not, the system records the decision so future rules can use it. For Milestone 0 only state_of_union_card and compact_ledger_delta are hard-bound.
- Every **Agent** invocation is driven by a **Skill** and receives only the output of a **Context projection**. Every agent produces a **Handoff**.
- All **Deterministic gates** run before any model-based review. If a **Deterministic gate** becomes a true blocker, a human gate is required. Negative constraints belong in gates, not in prompts. The negative-framing detector applies to projected context and to any proposed skill or output before commit. Gates consult the **Failure catalog**. Deterministic-gates-first is a Harness invariant. Anti-drift tools are Deterministic gates drawn from the **Tools catalog**.
- When a model is used to cross a gap, a subsequent review step may propose that the successful path become a new **Deterministic gate** (the rule ratchet).
- A **Council** is used only for high-leverage steps after deterministic gates have already passed.
- **Crawling review** watches for stale gates, glossary drift, and ADR/code divergence and escalates rather than silently fixing.
- **User configuration** is isolated per user; the core system remains agnostic to any individual's model, tool, or preference choices.
- **Dev harness** works on the system; **Prod harness** works in the system for end users.
- One harness produces one primary output. When multiple actions are required, the harness emits separate structured results that are routed to distinct downstream harnesses after deterministic checks. A skill-writing harness returns the skill text; it does not also commit to GitHub. A later harness (or deterministic step) performs the commit after review gates pass. A wider card covering multiple steps is allowed when explicitly chosen.
- A **Coordination layer** (LiteLLM, LangGraph, CrewAI, etc.) is selected from the **Choice catalog** and is never required for the core loop.
- The harness loop is dynamic in the sequence of steps (driven by Ledger state, rules, and the **Failure catalog**) while remaining bounded: agents stay stateless, the harness remains the single driver, and no principle is added that requires a new layer.
- Principles live in a **Principles catalog** and are consulted as data; they are not agent state.
- Secrets and API keys live only in a user-specific **Secrets catalog** outside any public repository.
- Anti-drift enforcement (dead code, unused dependencies, import boundaries, schema strictness, complexity limits) is a set of Deterministic gates selected from the **Tools catalog** and runs on every commit.

## Flagged ambiguities

- "Stateless system" was previously used to mean the entire product. Resolved: only the **Agents** are stateless; the **Harness** and **Ledger** hold state.
- **Harness** is the preferred term. Runner remains acceptable when referring specifically to the loop. Positive check: when runner appears, prefer harness if it is more suitable.
- Model selection is a concern of the **Harness**; skill selection is a user-facing catalog concern.
- All layers (gates, models, humans) are fallible by design. The system does not assume any single gate is permanently correct.
- Glossary compliance checks only domain terms that are being introduced as project-specific concepts; ordinary English words are not required to be defined.
- Output format is selected from the **Choice catalog** according to deterministic rules and user preference, not a fixed default. For Milestone 0 only two formats are hard-bound.
- Skill files: Core skills inherited by all; orchestrator skills at root; subagent skills in `skills/` catalog. Avoid a flat root full of individual skill files.
- Positive framing is a core skill. Negative constraints are expressed as deterministic gates.
- Negative-framing detector runs on projected context during a micro-step and on proposed skill or output text before commit.
- Catalogs currently live as prose in this file and PLAN.md. Future catalogs will be data files (prefer YAML) with stable identifiers; a meta-description will define the required fields.
- Handoff is a core skill and a catalog entry. Specific procedures vary by context.
- Deterministic-gates-first is a Harness runtime invariant, not a Core skill.
- Secrets catalog is user-specific and never stored in a public repository.
- Tools catalog holds anti-drift and quality tools that run as Deterministic gates.
