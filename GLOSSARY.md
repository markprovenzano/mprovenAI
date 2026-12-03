# mprovenAI

A system that puts multi-agent capabilities in the hands of non-technical users. Agents remain completely stateless; the only durable state lives in an external ledger that is the single source of truth. Every layer (deterministic gates, models, humans) is assumed fallible; the system crawls for inconsistencies. The system is multi-user and agnostic: each user has their own configuration; no personal model, tool, or setting choices are hardcoded.

## Language

**Agent**:
A single invocation of a model that receives a complete prompt and returns a complete response. It holds no memory of previous calls.
_Avoid_: bot, worker, process

**Stateless agent**:
An **Agent** that holds no mutable state between invocations. Any information it needs must be passed in the prompt for that call.
_Avoid_: pure function (too narrow)

**Ledger**:
The single source of truth (database or versioned file) that records current phase, open questions, artifacts, attempt counts, and audit log. Only the **Harness** (or a tightly controlled adapter) writes to it.
_Avoid_: state store, database, memory

**Harness**:
The software layer around the model that drives one micro-step: loads the current **Ledger** state, projects a minimal context, invokes at most one **Agent** (or a pure handler), runs all **Deterministic gates**, validates the proposed delta, and commits. Industry standard term (Agent = Model + Harness). It may be implemented as pure deterministic code or as a tightly-scoped agent whose only job is this drive loop; the choice is recorded in an ADR.
_Avoid_: runner (used by some SDKs for the loop itself, but not the dominant industry term), orchestrator, controller

**User configuration**:
Per-user settings (preferred models, tools, password stores, coordination layers, weights, budgets, etc.) that are completely isolated. The system ships with no hardcoded personal choices; each end user supplies or selects their own.
_Avoid_: personal settings, my config

**Skill**:
A versioned, isolated contract (usually markdown) that tells an **Agent** how to perform one kind of step, plus its exit conditions.
_Avoid_: prompt, template, plugin

**Context projection**:
A pure function that, given the **Ledger** and the name of the current microstep, builds the exact minimal prompt the **Agent** is allowed to see. No conversation history is ever passed.
_Avoid_: prompt builder, context assembler

**Deterministic gate**:
A zero-token check (schema validator, linter, type checker, unit test, AST rule, glossary-compliance check, etc.) that runs on every candidate output before any model gate and before the result can affect the **Ledger**. Gates are themselves assumed fallible and are kept in sync with the source of truth; stale or disagreeing gates are surfaced for review.
_Avoid_: validator, check, filter

**Council**:
Running the same projected context against N models in parallel, then reducing their outputs with a deterministic rule. Used only after **Deterministic gates** have passed and only for high-leverage steps. Council members are assumed fallible; disagreement is expected and resolved by the reduction rule or escalated.
_Avoid_: ensemble, voting system, multi-model

**ADR (Architecture Decision Record)**:
A short, dated document capturing one hard-to-reverse decision, the alternatives considered, and the reason for the choice. Creation of a new ADR requires a human gate; CI enforces that the ADR exists when the identification rule triggers. ADRs themselves can be superseded when later evidence shows they were wrong.
_Avoid_: design doc, decision log

**High-stakes domain**:
A task the system has marked (via keyword list, skill, or user label) as requiring extra confirmation or heavier compute.
_Avoid_: important task, critical path

**Crawling review**:
A background or on-change process that continuously looks for inconsistencies between the **Ledger**, **Deterministic gates**, source-of-truth documents, and recent model outputs. It surfaces candidates for human or multi-model review rather than auto-applying changes.
_Avoid_: linter, continuous audit

## Relationships

- A **Harness** owns the step-by-step advance of the **Ledger** and invokes **Stateless agents** only when a gap cannot be crossed by existing **Deterministic gates**.
- Every **Agent** invocation is driven by a **Skill** and receives only the output of a **Context projection**.
- All **Deterministic gates** run before any model-based review. If a **Deterministic gate** becomes a true blocker, a human gate is required.
- When a model is used to cross a gap, a subsequent review step may propose that the successful path become a new **Deterministic gate** (the rule ratchet).
- A **Council** is used only for high-leverage steps after deterministic gates have already passed.
- **Crawling review** watches for stale gates, glossary drift, and ADR/code divergence and escalates rather than silently fixing.
- **User configuration** is isolated per user; the core system remains agnostic to any individual's model, tool, or preference choices.

## Flagged ambiguities

- "Stateless system" was previously used to mean the entire product. Resolved: only the **Agents** are stateless; the **Harness** and **Ledger** hold state.
- "Harness" vs "Runner": **Harness** is the preferred industry-standard term for the drive/scaffolding layer. **Runner** may appear in some SDKs for the loop itself but is not used here as the primary term.
- "Router" was used for both model selection and skill selection. Resolved: model selection is a concern of the **Harness**; skill selection is a user-facing catalog concern.
- All layers (gates, models, humans) are fallible by design. The system does not assume any single gate is permanently correct.
- Glossary compliance checks only domain terms that are being introduced as project-specific concepts; ordinary English words are not required to be defined.
