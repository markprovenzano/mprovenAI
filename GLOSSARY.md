# mprovenAI

A system that puts multi-agent capabilities in the hands of non-technical users. Agents remain completely stateless; the only durable state lives in an external ledger that is the single source of truth.

## Language

**Agent**:
A single invocation of a model that receives a complete prompt and returns a complete response. It holds no memory of previous calls.
_Avoid_: bot, worker, process

**Stateless agent**:
An **Agent** that holds no mutable state between invocations. Any information it needs must be passed in the prompt for that call.
_Avoid_: pure function (too narrow)

**Ledger**:
The single source of truth (database or versioned file) that records current phase, open questions, artifacts, attempt counts, and audit log. Only the **Harness** writes to it.
_Avoid_: state store, database, memory

**Harness**:
The deterministic engine that reads the **Ledger**, projects context, calls one **Agent**, validates the result, and commits the new state. The **Harness** is allowed to be stateful; the **Agents** are not.
_Avoid_: orchestrator, runner, controller

**Skill**:
A versioned, isolated contract (usually markdown) that tells an **Agent** how to perform one kind of step, plus its exit conditions.
_Avoid_: prompt, template, plugin

**Context projection**:
A pure function that, given the **Ledger** and the name of the current microstep, builds the exact minimal prompt the **Agent** is allowed to see. No conversation history is ever passed.
_Avoid_: prompt builder, context assembler

**Deterministic gate**:
A zero-token check (schema validator, linter, type checker, unit test, AST rule) that runs on every candidate output before it can affect the **Ledger**.
_Avoid_: validator, check, filter

**Council**:
Running the same projected context against N models in parallel, then reducing their outputs with a deterministic rule.
_Avoid_: ensemble, voting system, multi-model

**High-stakes domain**:
A task the system has marked (via keyword list, skill, or user label) as requiring extra confirmation or heavier compute.
_Avoid_: important task, critical path

## Relationships

- A **Harness** owns the **Ledger** and invokes **Stateless agents**.
- Every **Agent** invocation is driven by a **Skill** and receives only the output of a **Context projection**.
- A **Deterministic gate** must pass before any result is written to the **Ledger**.
- A **Council** is used only for high-leverage steps; routine steps use a single model.

## Flagged ambiguities

- "Stateless system" was previously used to mean the entire product. Resolved: only the **Agents** are stateless; the **Harness** and **Ledger** hold state.
- "Router" was used for both model selection and skill selection. Resolved: model selection is a concern of the **Harness**; skill selection is a user-facing catalog concern.
