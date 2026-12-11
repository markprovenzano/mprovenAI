# mprovenAI Plan (Retired Pointer)

`PLAN.md` has retired as the chronological checklist upon completion of Milestone 4. All active design invariants, future capabilities, domain terminology, and upcoming work now live in their dedicated authoritative homes:

- Architecture and Governance: `docs/architecture.md` — enduring system invariants, dynamic adaptive **Harness** loop, layered `src/mprovenAI/` structure, gate rollout rules, enterprise guardrail roadmap, and RL-ready trajectory design.
- Owning catalog decisions: `catalogs/loop_topologies.json`, `catalogs/harnesses.json`, `catalogs/gates.json`, `catalogs/secrets.json`, and `catalogs/principles.json` hold permanent architectural invariants for the harness loop, package boundaries, and secret resolution.
- Domain Language: `GLOSSARY.md` — authoritative definitions for every project domain term, verified on every commit by the **Domain-term check**.
- Capabilities and Planned Roadmap Data: `catalogs/` and `catalogs/schemas/` — strict Draft 2020-12 schema-validated JSON catalogs tracking every `"active"` and `"planned"` tool, gate, harness, model slot, router, resilience policy, role, input format, output format, memory backend, telemetry pipeline, secret adapter, skill, principle, and template.
- Backlog and Work Queue: GitHub Issues (`markprovenzano/mprovenAI`) — active slice prioritization, issue tracking, and milestone execution.
- Cold-Start Session State: `HANDOFF.md` — compact self-contained **Handoff** for fresh stateless sessions.
- Derived Project Overview: `README.md` — human- and agent-friendly summary refreshed by the **README reflection loop**.
