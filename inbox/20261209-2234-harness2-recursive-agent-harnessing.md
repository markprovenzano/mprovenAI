---
id: 20261209-2234-harness2-recursive-agent-harnessing
title: Harness² Recursive Agent Harnessing (Propose–Probe–Compose)
status: pending
destination: ai-core
source_repo: https://github.com/google-research/harness2
notebook_spoke: Agent Harnesses & Workflow Patterns
target_scope:
  - catalogs/harnesses.json
  - harness/run_gates.py
  - tests/
---

# Harness² Recursive Agent Harnessing

## Objective
Evaluate and adapt the Harness² (`google-research/harness2`) Propose–Probe–Compose recursive agent harnessing pattern and persistent lesson-retention mechanism for offline prompt/guardrail/harness optimization in the `mprovenAI` / `ai-core` ecosystem without placing multi-rollout CLI executors (`OpenCode`/`Codex`) or unsandboxed network/shell execution inside live production request paths.

## Key Requirements
- Keep multi-rollout probing (`k` parallel or sequential Propose–Probe–Compose steps) in offline evaluation or tuning workflows rather than live user-facing inference routes.
- Map Harness²'s editable harness surface (system prompt, guardrails, memory, tool guidance, subagents, skills, scripts, plugins) cleanly onto data-driven JSON catalogs and deterministic verification gates.
- Maintain sandboxing, network restrictions, and schema/anti-hallucination guarantees when testing candidate harness variants.

## Acceptance Criteria
- Documented integration boundary showing how offline Harness²-style refinement feeds static catalog configurations for `mprovenAI` / `ai-core`.
- Zero unsandboxed executor or live-path latency regressions in production orchestration.
- Passes repository validation checks cleanly.
