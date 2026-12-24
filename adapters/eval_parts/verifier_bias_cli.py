"""Offline ``eval_sweep --verifier-bias`` CLI helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.runtime_policy import redact_payload_values

from .verifier_bias import calibrate_verifier_bias, format_verifier_bias_lines


def _mapping_rows(items: Sequence[Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in items if isinstance(item, Mapping)]


def _jsonl_runs(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parsed = json.loads(line)
        if isinstance(parsed, Mapping):
            rows.append(dict(parsed))
    return rows


def _load_runs_payload(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".jsonl":
        return _jsonl_runs(text)
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return _mapping_rows(parsed)
    if isinstance(parsed, Mapping) and isinstance(parsed.get("runs"), list):
        return _mapping_rows(parsed["runs"])
    raise ValueError(f"expected verifier-bias runs in {path}")


def add_verifier_bias_args(parser: Any) -> None:
    """Register offline verifier-bias audit flags on an ``eval_sweep`` CLI parser."""
    parser.add_argument(
        "--verifier-bias",
        action="store_true",
        help="Grade recorded eval runs for verifier bias and rubber-stamp drift.",
    )


def handle_verifier_bias_cli(args: Any) -> int:
    """Execute ``--verifier-bias`` against recorded runs and print a redacted report."""
    source = getattr(args, "trajectory_input", None) or getattr(args, "digest_only", None)
    if not source:
        print("Verifier bias audit needs --trajectory-input or --digest-only with recorded runs.")
        return 1
    runs = _load_runs_payload(Path(str(source)))
    bias = calibrate_verifier_bias(runs)
    report: dict[str, Any] = {
        "status": "flagged" if bias.get("status") == "flagged" else "ok",
        "mode": "verifier_bias_audit",
        "verifier_bias": bias,
        "catalogs_mutated": False,
    }
    redacted = dict(redact_payload_values(report, redact_pii=True))
    if getattr(args, "json_output", False):
        print(json.dumps(redacted, indent=2, sort_keys=True))
    else:
        print("=== mprovenAI Verifier Bias Calibration ===")
        print("\n".join(format_verifier_bias_lines({"verifier_bias": redacted["verifier_bias"]})))
        print("Catalogs mutated: False")
    return 0


__all__ = ["add_verifier_bias_args", "handle_verifier_bias_cli"]
