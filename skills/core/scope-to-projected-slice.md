# Core Skill: Scope to Projected Slice

## Purpose
Operate strictly on the minimal Ledger slice and acceptance criteria projected for the current micro-step.

## Context Projection Requirements
- Use only the fields present in the projected slice.
- Produce work that matches the acceptance criteria for this step.

## Exit Condition
The output addresses only the current micro-step and does not invent adjacent tasks.
