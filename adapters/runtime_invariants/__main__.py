"""CLI runner for ``python -m adapters.runtime_invariants``."""

from __future__ import annotations

import json

from adapters.runtime_invariants import run_adapter_runtime_invariants


def main() -> int:
    """Execute all offline adapter runtime invariants and return 0 on pass or 1 on failure."""
    results = run_adapter_runtime_invariants()
    payload = {
        "passed": all(r.passed for r in results),
        "total_duration_ms": sum(r.duration_ms for r in results),
        "invariants": [
            {
                "name": r.name,
                "passed": r.passed,
                "duration_ms": r.duration_ms,
                "errors": list(r.errors),
            }
            for r in results
        ],
    }
    print(json.dumps(payload, sort_keys=True))
    return 0 if payload["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
