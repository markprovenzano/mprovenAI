# mprovenAI Plan (Retired Pointer)

`PLAN.md` is a concise pointer. Active design invariants, future capabilities, domain terminology, and upcoming work live in their authoritative homes:

- Architecture and Governance: `docs/architecture.md` — enduring system invariants, dynamic adaptive **Harness** loop, and the modular `src/mprovenAI/harness/` layout (`loop/`, `policy/`, `routing_engine/`, `gate_runners/`, `catalog_hygiene_checks/`, `code_check_rules/`, `skill_engine/`, `onboarding_engine/`) behind thin facades.
- Owning catalog decisions: `catalogs/loop_topologies.json`, `catalogs/harnesses.json`, `catalogs/gates.json`, `catalogs/secrets.json`, and `catalogs/principles.json` hold permanent architectural invariants for the harness loop, package boundaries, size ratchets, and secret resolution.
- Domain Language: `GLOSSARY.md` — authoritative definitions for every project domain term, verified on every commit by the **Domain-term check**.
- Capabilities and Planned Roadmap Data: `catalogs/` and `catalogs/schemas/` — strict Draft 2020-12 schema-validated JSON catalogs. Entity catalogs stay in third normal form. Live slice inventories live only in `catalogs/roadmap.json` and `catalogs/roadmap_completed.json`.
- Backlog and Work Queue: GitHub Issues (`markprovenzano/mprovenAI`) — active slice prioritization, issue tracking, and milestone execution.
- Cold-Start Session State: `HANDOFF.md` — compact self-contained **Handoff** for fresh stateless sessions.
- Derived Project Overview: `README.md` — human- and agent-friendly summary refreshed by the **README reflection loop**.
- Verification: activate `.venv` and run `python -m mprovenAI.harness.run_gates`, unit tests with coverage at or above 80%, and `pre-commit run --all-files` ahead of every pull request. Tests use synthetic fixtures for algorithms and structural invariants for live catalogs.
