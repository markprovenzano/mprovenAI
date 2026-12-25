"""Offline ``eval_sweep --verifier-bias`` CLI helpers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

from .metrics import trajectory_to_run_record
from .verifier_bias import calibrate_verifier_bias, format_verifier_bias_lines

DEFAULT_VERIFIER_BIAS_TRACE_PATH = Path("ledger/eval_traces.jsonl")
_EVAL_TRACE_PATH_ENV = "MPROVEN_EVAL_TRACE_PATH"


def _mapping_rows(items: Sequence[Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in items if isinstance(item, Mapping)]


def _normalize_trace_row(parsed: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize either a raw ``rl_trajectory_record`` or a pre-digested eval run mapping."""
    if "slot_id" in parsed and "agreement_status" in parsed:
        return dict(parsed)
    if "selected_model_id" in parsed or "checker_evaluation" in parsed:
        row = trajectory_to_run_record(parsed)
        if isinstance(lift := parsed.get("skill_lift_telemetry"), Mapping):
            row["canary_grade"] = dict(lift)
        for key in ("benchmark_passed", "provider", "checker_provider", "split"):
            if key in parsed:
                row[key] = parsed[key]
        return row
    return dict(parsed)


def _jsonl_runs(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        try:
            parsed = json.loads(clean)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, Mapping):
            rows.append(_normalize_trace_row(parsed))
    return rows


def _load_runs_payload(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".jsonl":
        return _jsonl_runs(text)
    parsed = json.loads(text)
    if isinstance(parsed, list):
        return [_normalize_trace_row(item) for item in _mapping_rows(parsed)]
    if isinstance(parsed, Mapping) and isinstance(parsed.get("runs"), list):
        return [_normalize_trace_row(item) for item in _mapping_rows(parsed["runs"])]
    raise ValueError(f"expected verifier-bias runs in {path}")


def _load_slot_provider_map(catalogs_dir: Path | None = None) -> dict[str, str]:
    target = (catalogs_dir or Path("catalogs")) / "models.json"
    loaded, err = load_catalog_payload(target)
    if err is not None or not isinstance(loaded, Mapping):
        return {}
    models = loaded.get("models")
    if not isinstance(models, Sequence) or isinstance(models, str | bytes):
        return {}
    return {
        str(entry["model_id"]).strip(): str(entry["provider"]).strip()
        for entry in models
        if isinstance(entry, Mapping)
        and str(entry.get("model_id") or "").strip()
        and str(entry.get("provider") or "").strip()
    }


def _resolve_source_path(args: Any, default_source: str | Path | None) -> Path:
    for attr in ("trajectory_input", "digest_only", "trajectory_log"):
        raw = getattr(args, attr, None)
        if isinstance(raw, str) and raw.strip():
            return Path(raw.strip())
    if default_source is not None and str(default_source).strip():
        return Path(str(default_source).strip())
    if env_path := os.environ.get(_EVAL_TRACE_PATH_ENV, "").strip():
        return Path(env_path)
    return DEFAULT_VERIFIER_BIAS_TRACE_PATH


def add_verifier_bias_args(parser: Any) -> None:
    """Register offline verifier-bias audit flags on an ``eval_sweep`` CLI parser."""
    parser.add_argument(
        "--verifier-bias",
        action="store_true",
        help=(
            "Grade recorded eval runs or ledger/eval_traces.jsonl for verifier bias "
            "and rubber-stamp drift."
        ),
    )


def handle_verifier_bias_cli(
    args: Any,
    *,
    default_source: str | Path | None = None,
    catalogs_dir: Path | None = None,
) -> int:
    """Execute ``--verifier-bias`` against recorded runs or ``ledger/eval_traces.jsonl``."""
    target = _resolve_source_path(args, default_source)
    if not target.is_file():
        print(
            f"Recorded eval traces file not found at {target}; run an eval sweep with "
            "--benchmark or pass --trajectory-input <path>."
        )
        return 1
    runs = _load_runs_payload(target)
    provider_map = _load_slot_provider_map(catalogs_dir)
    bias = calibrate_verifier_bias(runs, provider_map=provider_map or None)
    report: dict[str, Any] = {
        "status": "flagged" if bias.get("status") == "flagged" else "ok",
        "mode": "verifier_bias_audit",
        "source_path": str(target),
        "verifier_bias": bias,
        "catalogs_mutated": False,
    }
    redacted = dict(redact_payload_values(report, redact_pii=True))
    if getattr(args, "json_output", False):
        print(json.dumps(redacted, indent=2, sort_keys=True))
    else:
        print("=== mprovenAI Verifier Bias Calibration ===")
        print(f"Source: {redacted['source_path']}")
        print("\n".join(format_verifier_bias_lines({"verifier_bias": redacted["verifier_bias"]})))
        print("Catalogs mutated: False")
    return 0


__all__ = [
    "DEFAULT_VERIFIER_BIAS_TRACE_PATH",
    "add_verifier_bias_args",
    "handle_verifier_bias_cli",
]
