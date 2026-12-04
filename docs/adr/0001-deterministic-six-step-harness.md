# ADR 0001: Pure Deterministic 6-Step Harness Loop with Disk Ledger

- Status: Proposed (Candidate — awaiting **ADR human gate** approval)
- Date: 2026-12-04
- Scope: `harness/harness.py`, `projection/project.py`, `harness/validate.py`, `ledger/schema.json`, `schemas/step_decision.json`

## ADR Trigger Criteria Assessment

This decision satisfies all three **ADR trigger criteria** recorded in `PLAN.md` and `GLOSSARY.md`:

1. Hard-to-reverse impact across modules or workflows: the control loop boundary determines how `ledger/`, `projection/`, `schemas/`, `harness/`, `tests/`, and future model/coordination adapters interact, and establishes atomic disk replay as the reliability contract.
2. Surprising behavior or scope: **Agents** hold zero conversational memory and receive only a pure projected Ledger slice; zero-token **Deterministic gates** run before any model invocation and before any commit; one **Harness** produces one primary output.
3. Real trade-off across alternatives: deterministic code orchestration trades built-in agent-framework convenience for predictable replay, zero-token gating, and framework independence.

## Context

`GLOSSARY.md` notes that the **Harness** drive loop may be implemented as pure deterministic code or as a tightly-scoped agent whose sole responsibility is driving microsteps, and specifies that this choice is recorded in an **ADR**. Milestones 0, 1, and 2 Slice 1 proved a synchronous Python 6-step loop with crash-recovery replay from `ledger/current.json`, pure **Context projection** (`projection/project.py`), and JSON Schema validation (`harness/validate.py` + `schemas/step_decision.json`) running entirely at zero token cost.

## Candidate Decision

Implement and retain the core **Harness** as a single pure deterministic 6-step loop in `harness/harness.py` backed by the disk **Ledger** (`ledger/current.json`) as the sole durable state:

1. Load active state exclusively from the disk **Ledger**.
2. Project a minimal, deep-copied context slice via `projection/project.py`.
3. Execute zero-token **Deterministic gates** on projected context.
4. Invoke at most one narrow handler or **Stateless agent** with the projected slice.
5. Validate the returned delta against `schemas/step_decision.json` via `harness/validate.py` and run output framing checks.
6. Commit the updated **Ledger** atomically to disk via temporary file replacement.

Auxiliary routines such as the **README reflection loop** (`harness/reflect_readme.py`) stay outside the 6-step loop, and any **Coordination layer** (`litellm`, `langgraph`, `crewai`) stays optional as a selectable entry in `catalogs/choice.json`.

## Alternatives Considered

### Option A: Pure Deterministic 6-Step Python Loop + Disk Ledger (Candidate Selection)
- Strengths: deterministic crash-recovery replay, zero-token pre-call and post-call gating, minimal stdlib dependency surface, clean layer boundaries, and complete model/framework agnosticism.
- Trade-offs: dynamic step transitions and future multi-step graphs must be modeled explicitly via **Ledger** state, catalogs, or optional downstream adapters rather than implicit agent memory.

### Option B: Tightly-Scoped LLM Agent as the Drive Loop
- Strengths: flexible handling of ambiguous control-flow transitions without explicit state-table updates.
- Trade-offs: introduces nondeterminism, token cost, and fallible model behavior into the control plane itself, weakening deterministic replay guarantees and complicating zero-token gating before model execution.

### Option C: External Coordination Framework as Mandatory Core Runtime
- Strengths: provides prebuilt graph execution, retries, and observability primitives out of the box.
- Trade-offs: couples core **Ledger** and **Harness** invariants to a single external vendor/library lifecycle, conflicting with the repository's agnostic **Choice catalog** and layered import boundaries (`adapters/` outside core).

## Consequences

- Every future model adapter (Milestone 3+) plugs into step 4 through a narrow projected-slice contract while reusing steps 1, 2, 3, 5, and 6 unchanged.
- Crash recovery and replay tests (`tests/test_replay.py`, `tests/test_projection_and_validation.py`) remain fast, deterministic, and independent of external services.
- Optional **Coordination layer** integrations remain selectable via `catalogs/choice.json` in a future `adapters/` package rather than expanding core layers.
- Acceptance of this candidate **ADR** requires explicit human approval under the **ADR human gate** before its status transitions from `Proposed` to `Accepted`.
