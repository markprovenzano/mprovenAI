# mprovenAI

Stateless multi-agent system designed for both non-technical users and AI development harnesses.

## Current Status

Derived from `catalogs/gates.json`: catalogs/gates.json (gates): 33 active, 11 planned (44 total).

## Quick Start

```bash
PYTHONPATH=src PYTHONUTF8=1 python -m mprovenAI.harness.run_gates
PYTHONPATH=src PYTHONUTF8=1 python -m unittest discover -s tests -v
pre-commit run --all-files
```

## Where Everything Lives

- `src/mprovenAI/` — core package (`harness/` loop and gates, `projection/` context slicing).
- `catalogs/` & `catalogs/schemas/` — strict Draft 2020-12 JSON catalogs for all capabilities.
- `docs/architecture.md` & `docs/adr/` — system architecture and Architecture Decision Records.
- `GLOSSARY.md` — authoritative repository domain language.
- `HANDOFF.md` — compact cold-start handoff for fresh sessions.
- GitHub Issues — active roadmap and work backlog (`PLAN.md` is retired to a concise pointer).
