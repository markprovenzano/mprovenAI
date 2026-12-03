---
name: glossary-compliance
version: 1.0.0
---

# Glossary compliance

A versioned, isolated **Skill** contract for one kind of step: check that any new domain term introduced in code or docs is defined in `GLOSSARY.md`. This check is a **Deterministic gate**. Do not invent glossary entries in this file; use only terms already defined in `GLOSSARY.md`.

## Domain terms vs ordinary English

A **domain term** is a project-specific concept being introduced or used as if it had a defined meaning in this system. Typical signals: a capitalized or consistently named noun for a first-class object, role, process, or artifact (for example **Agent**, **Harness**, **Ledger**, **Skill**, **Deterministic gate**, **Context projection**, **Choice catalog**, **Council**, **ADR**, **Crawling review**, **User configuration**).

Ordinary English is ignored. Everyday words, standard programming or tooling vocabulary, and terms already defined in `GLOSSARY.md` are not flagged. This is not a spellchecker.

## Preferred terms (positive framing)

State the preferred term; allow a documented alias only in its accepted context.

- **Harness** is preferred. Runner is acceptable when the context is clearly the loop itself. When "runner" appears, prefer **Harness** if it is more suitable.
- **Dev harness** works on the system; **Prod harness** works in the system for end users.
- Only **Agents** are stateless; the **Harness** and **Ledger** hold state.
- Prefer an existing glossary term over a new synonym or coinage.

## Procedure

1. Collect candidate terms from the change (identifiers, headings, and defined terms in docs).
2. Drop ordinary English, standard technical vocabulary, and terms already in `GLOSSARY.md` (including accepted aliases in their accepted context).
3. Any remaining item is an undefined domain term.

For each undefined term, flag it and say what to do: add a definition to `GLOSSARY.md` in the same commit or PR, or replace it with an existing glossary term.

## Exit conditions

- **Pass.** No new undefined domain terms, and preferred terms (or an allowed alias in the accepted context) are used. Output: `PASS` plus a one-line confirmation.
- **Fail.** A new domain term is missing from `GLOSSARY.md`, or a preferred term should replace a poorer synonym. Output: `FAIL`, each term, where it appears, and the required action (define it in `GLOSSARY.md`, or use the existing term).

Do not accept the change while the result is `FAIL`.
