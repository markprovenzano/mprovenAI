# ADR 0003: Isolated `adapters/` Protocol Boundary, `secret://` Resolution, and Runtime Redaction Gates

- Status: Proposed (Candidate — awaiting **ADR human gate** approval)
- Date: 2026-12-06
- Scope: `adapters/`, `src/mprovenAI/harness/code_checks.py`, `src/mprovenAI/harness/runtime_policy.py`, `src/mprovenAI/harness/harness.py`, `src/mprovenAI/harness/run_gates.py`, `catalogs/gates.json`, `catalogs/secrets.json`, `catalogs/models.json`, `catalogs/telemetry.json`

## ADR Trigger Criteria Assessment

This decision satisfies all three **ADR trigger criteria** recorded in `docs/architecture.md` and `GLOSSARY.md`:

1. Hard-to-reverse impact across modules or workflows: establishing the **Adapter boundary** outside `src/mprovenAI/` defines how every future model provider, secret vault, and observability exporter integrates with the **Harness** while keeping `src/mprovenAI/` free of vendor SDKs and raw credential bytes.
2. Surprising behavior or scope: core modules pass only opaque `secret://` **Secret reference** URIs and dependency-inverted callables (`StepHandler`, `TelemetryCallback`), while concrete credential resolution occurs strictly inside `adapters/` at the external transport edge, wrapped behind a redacting `SecretValue` container; `catalogs/models.json` stays strictly schema-validated with zero empty-model or zero-active enforcement while `model_activation_gate` validates readiness invariants ahead of live execution.
3. Real trade-off across alternatives: consolidating model, secret, and telemetry protocols into an external `adapters/` package adds an explicit composition boundary at the caller entrypoint in exchange for zero vendor lock-in, guaranteed pure **Context projection**, and verifiable secret isolation across the **Ledger**, projected prompts, roadblocks, and **RL trajectory record** exports.

## Context

Through Milestone 5 Slice 5.4, the **Harness** loop executes purely from JSON catalogs (`catalogs/harnesses.json`, `catalogs/models.json`, `catalogs/routers.json`, `catalogs/input_formats.json`, `catalogs/resilience.json`) with deterministic handlers, pure **Context projection**, selectable roadblock persistence modes, and counterfactual **Shadow evaluation**. Ahead of live local and routed model activation in Slice 5.6, the repository requires a durable contract governing how external model providers (`ollama`, `litellm`, `openai_compatible`), external credential stores (`bitwarden`, `os_keyring`, `openbao`, `infisical`), and external telemetry exporters (`local_stdout_minimal`, `otel_langfuse_prod`, `otel_phoenix_eval`) interact with `src/mprovenAI/` without leaking raw credentials or vendor dependencies into core runtime modules.

## Candidate Decision

Adopt four coordinated boundary and safety contracts in Milestone 5 Slice 5.5:

1. Consolidated Isolated `adapters/` Protocol Package (`adapters/contracts.py`): define provider-agnostic stdlib-only `Protocol` contracts for `ModelAdapter`, `SecretResolver`, and `TelemetryExporter` strictly outside `src/mprovenAI/`. Callers compose concrete adapters into `StepHandler` and `TelemetryCallback` callables via `build_step_handler_from_adapter` and `build_telemetry_callback` at the application edge so `src/mprovenAI/` maintains zero imports from `adapters/`, verified on every run by the **Module boundary check**.
2. Opaque `secret://` **Secret reference** Passing with Edge-Only Resolution: core catalogs (`catalogs/models.json`, `catalogs/secrets.json`) and **Harness** metadata store and propagate solely structured `secret://<adapter_id>/<scope>/<key_name>` URIs. `SecretResolver.resolve(...)` resolves credentials exclusively inside `adapters/` and returns a `SecretValue` wrapper whose `str()` and `repr()` emit `[REDACTED_SECRET]`, exposing `.reveal()` solely at the outbound transport edge.
3. Active **Runtime secret redaction gate** (`runtime_secret_redaction_gate`): verify projected prompts in `pre_call_gates`, candidate step decisions and **Ledger** snapshots in `post_call_gates`, roadblock captures, and emitted **RL trajectory record** payloads in `emit_telemetry` remain free of unredacted secret patterns and PII patterns.
4. Active **Model activation gate** (`model_activation_gate`): validate `catalogs/models.json` cross-referenced with `catalogs/secrets.json`, `catalogs/telemetry.json`, `catalogs/input_formats.json`, and `catalogs/harnesses.json` for valid `adapter_type`, token-window bounds (`max_input_tokens + max_output_tokens <= context_window`), acyclic `fallback_chain` graphs, well-formed `secret://` URIs matching cataloged secret adapters, `privacy_tier` alignment, and active redaction compliance while permitting both `"planned"` and `"active"` entries (zero empty-model or zero-active enforcement).

## Alternatives Considered

### Option A: Single Consolidated `adapters/` Boundary ADR + Opaque `secret://` URIs (Candidate Selection)
- Strengths: unifies model, secret, and telemetry isolation under one coherent **Adapter boundary**; eliminates raw secret strings from `src/mprovenAI/` memory, **Ledger**, prompts, and traces; uses stdlib `Protocol` dependency inversion keeping core dependencies at zero.
- Trade-offs: callers wire adapter factories at the entrypoint rather than relying on implicit imports inside `src/mprovenAI/harness/harness.py`.

### Option B: Separate ADRs per Subsystem (Model, Secrets, Telemetry)
- Strengths: narrower individual review documents.
- Trade-offs: fragments a shared security and import-boundary invariant across three documents that evolve together ahead of Slice 5.6 live activation.

### Option C: Pass a Scoped Secret-Resolver Callable Directly Inside `src/mprovenAI/harness/`
- Strengths: allows core harness helpers to fetch credentials directly before invoking handlers.
- Trade-offs: places credential resolution inside the core **Harness** trust boundary, increasing accidental leakage surface in exception traces, projected payloads, and audit logs.

## Consequences

- `src/mprovenAI/projection/` remains strictly pure and `src/mprovenAI/harness/` retains zero imports from `adapters/` or vendor SDKs, enforced continuously by `module_boundary_check` and `lockfile_check`.
- Slice 5.6 can implement live local `ollama` and optional `litellm` adapters under `adapters/` against `ModelAdapter` and `SecretResolver` with zero edits to core orchestration invariants.
- Raw credentials stay strictly absent from `ledger/current.json`, companion JSONL roadblock logs, projected prompts, and exported **RL trajectory record** events.
- Acceptance of this candidate **ADR** requires explicit human approval under the **ADR human gate** ahead of transitioning its status from `Proposed` to `Accepted`.

## Catalog-Backed Option Set

To keep external secret backends, provider-agnostic model slots, and telemetry pipelines dynamically selectable behind the **Adapter boundary**, `catalogs/adrs.json` (`adr_id: "0003"`, `review_disposition: "catalog_backed"`) maps this ADR topic to three strict Draft 2020-12 catalogs:

- **Secrets catalog** (`catalogs/secrets.json`, schema `catalogs/schemas/secrets.json`): exposes `bitwarden` (preferred), `os_keyring` and `local_env` (fast paths), plus `openbao` and `infisical` backends dispatched dynamically by `SecretResolverRegistry`.
- **Models catalog** (`catalogs/models.json`, schema `catalogs/schemas/models.json`): exposes `local_gpu_default`, `local_cpu_fast`, `local_vllm_high_throughput`, `coordination_routed_default`, `cloud_reasoning_high_stakes`, and `cloud_long_context_synthesis` slots consumed by the **Generic transport adapter**.
- **Telemetry catalog** (`catalogs/telemetry.json`, schema `catalogs/schemas/telemetry.json`): exposes `local_stdout_minimal`, `otel_langfuse_prod`, and `otel_phoenix_eval` pipelines.
