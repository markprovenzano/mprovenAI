# ADR 0001: Pure Deterministic 6-Step Harness Loop with Disk Ledger

- Status: Proposed (Candidate — awaiting **ADR human gate** approval)
- Date: 2026-12-04
- Scope: `harness/harness.py`, `projection/project.py`, `harness/validate.py`, `ledger/schema.json`, `schemas/step_decision.json`

## ADR Trigger Criteria Assessment

This decision satisfies all three **ADR trigger criteria** recorded in `PLAN.md` and `GLOSSARY.md`:

1. Hard-to-reverse impact across modules or workflows: the control loop boundary determines how `ledger/`, `projection/`, `schemas/`, `harness/`, `tests/`, and future model or coordination adapters interact, and establishes atomic disk replay as the reliability contract.
2. Surprising behavior or scope: full statelessness across invocations — each call driven solely from a minimal **Ledger** projection and relying exclusively on its projected slice — is the explicit future goal that current incremental slices and deterministic stubs build toward; zero-token **Deterministic gates** run ahead of any model invocation and ahead of any commit; one **Harness** produces one primary output.
3. Real trade-off across alternatives: deterministic code orchestration trades built-in agent-framework convenience for predictable replay, zero-token gating, and framework independence.

## Context

`GLOSSARY.md` notes that the **Harness** drive loop may be implemented as pure deterministic code or as a tightly-scoped agent whose sole responsibility is driving microsteps, and specifies that this choice is recorded in an **ADR**. Milestones 0, 1, and 2 Slice 1 established a synchronous Python 6-step loop with crash-recovery replay from `ledger/current.json`, pure **Context projection** (`projection/project.py`), and JSON Schema validation (`harness/validate.py` + `schemas/step_decision.json`) running entirely at zero token cost. These incremental slices and deterministic stubs build systematically toward the explicit future goal of full statelessness across live **Agent** invocations.

## Candidate Decision

Implement and retain the core **Harness** as a single pure deterministic 6-step loop in `harness/harness.py` backed by the disk **Ledger** (`ledger/current.json`) as the sole durable state:

1. Load active state exclusively from the disk **Ledger**.
2. Project a minimal, deep-copied context slice via `projection/project.py`.
3. Execute zero-token **Deterministic gates** on projected context.
4. Invoke at most one narrow handler or **Stateless agent** with the projected slice.
5. Validate the returned delta against `schemas/step_decision.json` via `harness/validate.py` and verify positive framing on the output.
6. Commit the updated **Ledger** atomically to disk via temporary file replacement.

Auxiliary routines such as the **README reflection loop** (`harness/reflect_readme.py`) stay outside the 6-step loop, and any **Coordination layer** (`litellm`, `langgraph`, `crewai`) stays optional as a selectable entry in `catalogs/routers.json`.

## Alternatives Considered

### Option A: Pure Deterministic 6-Step Python Loop + Disk Ledger (Candidate Selection)
- Strengths: deterministic crash-recovery replay, zero-token pre-call and post-call gating, minimal stdlib dependency surface, clean layer boundaries, and complete model and framework agnosticism.
- Trade-offs: dynamic step transitions and future multi-step graphs are modeled explicitly via **Ledger** state, catalogs, or optional downstream adapters.

### Option B: Tightly-Scoped LLM Agent as the Drive Loop
- Strengths: flexible handling of ambiguous control-flow transitions through model reasoning.
- Trade-offs: introduces nondeterminism, token cost, and fallible model behavior into the control plane itself, complicating deterministic replay guarantees and pre-model zero-token gating.

### Option C: External Coordination Framework as Mandatory Core Runtime
- Strengths: provides prebuilt graph execution, retries, and observability primitives out of the box.
- Trade-offs: couples core **Ledger** and **Harness** invariants to a single external vendor or library lifecycle, conflicting with the repository's agnostic **Choice catalog** and layered import boundaries (`adapters/` outside core).

## Consequences

- Every future model adapter (Milestone 3+) plugs into step 4 through a narrow projected-slice contract while reusing steps 1, 2, 3, 5, and 6 unchanged, advancing incrementally toward full statelessness across invocations.
- Crash recovery and replay tests (`tests/test_replay.py`, `tests/test_projection_and_validation.py`) remain fast, deterministic, and self-contained.
- Optional **Coordination layer** integrations remain selectable via `catalogs/routers.json` in a future `adapters/` package while preserving the established layered structure.
- Acceptance of this candidate **ADR** requires explicit human approval under the **ADR human gate** before its status transitions from `Proposed` to `Accepted`.

## Catalog-Backed Option Set

Rather than locking the control loop, durable state store, or projection slice to a single static choice, `catalogs/adrs.json` (`adr_id: "0001"`, `review_disposition: "catalog_backed"`) maps this ADR topic to three strict Draft 2020-12 catalogs so profiles, callers, and future RL loops select options dynamically while keeping locked core deterministic safety invariants intact:

- **Loop topology catalog** (`catalogs/loop_topologies.json`, schema `catalogs/schemas/loop_topologies.json`): registers `deterministic_six_step` alongside `read_only_five_step_review`, `telemetry_seven_step`, `human_gated_seven_step`, `adversarial_eight_step`, `crawling_audit_seven_step`, and `council_nine_step_arbitration`.
- **Memory catalog** (`catalogs/memory.json`, schema `catalogs/schemas/memory.json`): registers `disk_ledger_default` alongside `roadblock_jsonl_queue`, `postgres_checkpoint_store`, `redis_ephemeral_cache`, and `user_isolated_vector_store`.
- **Input formats catalog** (`catalogs/input_formats.json`, schema `catalogs/schemas/input_formats.json`): registers `compact_phase_slice` alongside `minimal_ledger_slice`, `expanded_retry_slice`, and `audit_review_slice`.
