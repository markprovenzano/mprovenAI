# mprovenAI Glossary

Terms in bold are core architectural concepts or domain vocabulary for this project. The system must enforce that any new term introduced in `PLAN.md` or other specification files has a corresponding definition here.

## Core Architecture

**Harness**:
The deterministic control loop that drives one micro-step. It reads state from the **Ledger**, selects a **Stateless agent**, projects a minimal prompt, evaluates the response through **Deterministic gates**, and writes the outcome back to the **Ledger**. It runs locally, isolating the models from direct execution privileges unless explicitly granted by a gate.

**Stateless agent**:
An LLM invocation that has no memory, filesystem access, or state of its own. Its entire context is provided by the **Harness** via **Context projection** per step, and its output is evaluated by the harness before any state changes.

**Ledger**:
The single source of durable state for a task, residing on disk. It contains the current phase, accumulated context, audit logs, and decisions.

**Deterministic gate**:
A hardcoded, non-LLM check (e.g., regex, schema validation, linting, policy rules) that runs before an agent is called (to verify context) and after an agent responds (to verify output). If a gate fails, the system blocks progression and handles the failure.

**ADR**:
Architecture Decision Record. A file in `docs/adr/` that permanently records a choice meeting the **ADR trigger criteria**, capturing the context, alternatives considered, and the rationale. Requires **ADR human gate** approval to take effect.

**README reflection loop**:
A dedicated entry point or scheduled/on-merge routine outside the main 6-step loop that reads milestone status from `PLAN.md` and writes a concise summary into `README.md` as a derived view of the source of truth. No agent in the main loop updates `README.md`.

**Domain-term check**:
A deterministic check in `harness/run_gates.py` verifying that newly introduced domain terms (bolded headers) in target files have a matching definition in `GLOSSARY.md`. Ordinary English words, file names, and catalog section names are left undefined. Terms defined in the same change count as defined.

**Context projection**:
A pure function that, given the **Ledger** and the name of the current microstep, builds the exact minimal prompt the **Agent** is allowed to see. Conversation history stays outside the projected prompt.

**Handoff**:
A schema-validated, minimal payload (JSON or equivalent) presented to a model or human instead of a long open prompt. Used when a deterministic rule or user preference selects it. Output format is chosen from a configurable list rather than a fixed preference.

**Input formats catalog**:
The set of schema-validated data shapes accepted by agents and projection steps for incoming data ingestion. Stored as data in `catalogs/input_formats.json`.

**Output formats catalog**:
The set of selectable output schemas and payload shapes the system knows about (e.g., `state_of_union_card`, `compact_ledger_delta`). Stored as data in `catalogs/output_formats.json` so rules can map specific outputs to specific recipients without hardcoding.

**Harnesses catalog**:
The set of execution loop variants (e.g., `dev`, `prod`). Stored as data in `catalogs/harnesses.json`.

**Models catalog**:
The set of configurable AI models and routing endpoints, defining their static usage policies (rate limits, context windows, reset intervals). Stored as data in `catalogs/models.json` (planned for Milestone 5). Actual usage state lives in the **Ledger**.

**Roles catalog**:
The set of discrete agent personas (e.g., code-reviewer, security-auditor) defining their specific perspective and the checks they are responsible for enforcing. Stored as data in `catalogs/roles.json`.

**Checks catalog**:
A directory of verification rules, tests, and evaluations mapped to specific agent roles (e.g., `security-auditor`, `code-reviewer`). Stored as data in `catalogs/checks.json`.

**Failure catalog**:
A growing list of known failure conditions (drift, hallucination, bloat, model unavailable, infinite loop, etc.) that deterministic gates consult. New failure patterns can be added as data. Currently not yet a separate file; the concept is recorded here so gates can reference it.

**Principles catalog**:
Durable system design principles (e.g., "Positive framing in outputs", "Stateless agents") stored as data. Evaluated by agents during subjective reviews, but kept strictly out of active state.

**Secrets catalog**:
A user-specific catalog of credential stores and secret references (Bitwarden, OS keyring, and others). Lives entirely outside any public repository. The core system knows only that a secrets adapter may be selected from the Choice catalog; the actual secrets stay outside source of truth files.

**Templates catalog**:
A repository of structured document templates used for planning, execution, and reviews (e.g., pull request templates). Stored as data in `catalogs/templates.json`.

**Tools catalog**:
The set of deterministic anti-drift and quality tools (vulture, deptry, import-linter / tach, pyright, Pydantic, ruff, radon / xenon, pre-commit, etc.) that run as Deterministic gates. Stored as data so new tools can be added without code changes. Planned extensions include lockfile verification, vulnerability and license auditing, secret scanning, static security analysis, test coverage thresholds, software composition analysis, container and IaC scanning, unit and integration tests, end-to-end and smoke tests, build and artifact verification, signed commits, linear history, and deployment environment gates.

**Catalog meta-description**:
The description of how catalogs themselves are structured (required fields now, optional identifiers and weights later). Lives alongside the catalogs so the design of the catalog can evolve without changing code. Different catalog types (skills, models, handoffs, principles, secrets, tools, output formats) may have their own meta-entries.

**File-relationship catalog**:
A mapping of source files to the target files that depend on them (e.g., `PLAN.md` -> `README.md`). Stored as data so the **README reflection loop** and other propagation rules do not rely on hardcoded paths.

**Catalog-backed roadmap**:
A planned shift where open work lives in catalogs with priority scores, and the harness iterates the highest-priority open item. Milestones group related tools, checks, and catalog entries.

## System Boundaries and Safety

**Skill**:
A versioned, isolated contract (a prompt template + target JSON schema + verification rules) designed to do exactly one micro-step reliably. A skill does not hold state; it is loaded by the **Harness** into the projected context.

**Core skills**:
The foundational instructions inherited by all harnesses and agents by default (e.g., surface disagreement, adhere to the single source of truth, preserve the file-relationship catalog).

**User configuration**:
The isolated profile for a specific human user containing their API keys, preferred models, and local paths. This ensures the core system remains strictly multi-user and agnostic.

**Coordination layer**:
An optional catalog adapter (e.g., LiteLLM, LangGraph, CrewAI) used strictly for routing, usage tracking, or isolated parallel graphs. It does not replace the **Harness** as the final arbiter of state.

**ADR trigger criteria**:
The three conditions requiring an architecture decision to be formalized as an **ADR**: (1) hard-to-reverse impact across modules or workflows, (2) surprising behavior or scope, and (3) a real trade-off across alternatives.

**ADR human gate**:
A mandatory review step requiring explicit human approval before a proposed **ADR** can change from draft to accepted status.

**Crawling review**:
A background or on-change process that continuously looks for inconsistencies between source-of-truth files and code, surfacing potential drift or disagreement even when no single execution gate has failed.

**Dev harness**:
A variant of the harness that has permissions to modify the system itself (e.g., updating `PLAN.md`, writing new skills, altering gates).

**Prod harness**:
A variant of the harness that operates entirely within the boundaries of the established system, used for end-user product tasks.

**Handoff presence gate**:
A deterministic check in `harness/run_gates.py` verifying that every primary-output candidate payload contains a non-empty, positively framed summary designed to initialize the next step.

**Handoff check**:
A deterministic check that flags a handoff document missing a required section or cold-start marker.

**Gate ratchet check**:
A deterministic check in `harness/gates.py` (invoked via `harness/run_gates.py`) that validates a gap-crossing review record when a model crosses a gap beyond current **Deterministic gates**. A valid record captures `gap_description`, `decision` (`promote_to_gate` or `keep_model_only`), an affirmative stateless `rationale`, and when promoting to a gate, `target_gate` and `scope_files` aligned with the gate rollout rule.

**Domain-term check**:
A deterministic check in `harness/run_gates.py` verifying that newly introduced domain terms (bolded headers) in target files have a matching definition in `GLOSSARY.md`. Ordinary English words, file names, and catalog section names are left undefined. Terms defined in the same change count as defined.

**Projected prompt history check**:
A deterministic check that flags a projected agent prompt payload containing raw conversation history keys or text instead of a ledger-projected slice.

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

## Style and Lexicon Guidance

- **Harness** is the preferred term. Runner remains acceptable when referring specifically to the loop.
- Glossary compliance checks only domain terms that are being introduced as project-specific concepts; ordinary English words are left undefined.
- Positive framing is a core skill. Negative constraints are expressed as deterministic gates.
- Starter catalogs live as JSON data files under `catalogs/` (matching `catalogs/meta.json`), and remaining planned catalogs move from prose into `catalogs/*.json` with stable identifiers as milestones require them.
- README reflection loop and Handoff presence gate are defined here and recorded as plan entries in PLAN.md. README.md is a derived view; PLAN.md remains the source of truth.
- Domain-term check is defined here and runs in harness/run_gates.py.
- Security, quality, and governance checks are defined here and recorded as planned catalog entries in PLAN.md.