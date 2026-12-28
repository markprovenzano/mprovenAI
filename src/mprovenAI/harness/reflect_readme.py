"""Dedicated entry point that reflects live catalog and public snapshot status into README.md.

Runs outside the main harness loop. Triggered on schedule or ahead of merge to main.
The target stays a derived summary; catalogs, docs/public_snapshot.json, and
docs/architecture.md remain authoritative.
File relationships are read dynamically from catalogs/file_relationships.json.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import (
    iter_catalog_source_files,
    load_catalog_payload,
)

CATALOG = Path("catalogs/file_relationships.json")
DEFAULT_PUBLIC_SNAPSHOT_PATH = Path("docs/public_snapshot.json")
STATUS_START_MARKER = "<!-- BEGIN_REFLECT_STATUS -->"
STATUS_END_MARKER = "<!-- END_REFLECT_STATUS -->"
_COVERAGE_BADGE_RE = re.compile(
    r"\[!\[(?:Codecov|Coverage)\]\([^)]+\)\]\([^)]+\)",
    re.IGNORECASE,
)
_COV_GREEN_FLOOR = 80.0
_COV_YELLOW_FLOOR = 60.0


def load_relationships(catalog_path: Path = CATALOG) -> list[dict[str, Any]]:
    """Load the file-relationship catalog."""
    data, err = load_catalog_payload(catalog_path)
    if err is not None or data is None:
        return []
    relationships = data.get("relationships", [])
    return relationships if isinstance(relationships, list) else []


def summarize_catalog_status(source_path: Path) -> str:
    """Build a concise status summary from a JSON catalog or architecture source file."""
    if source_path.suffix == ".json" or source_path.is_dir():
        data, err = load_catalog_payload(source_path)
        if err is None and isinstance(data, dict):
            for key, entries in data.items():
                if isinstance(entries, list):
                    active = sum(
                        1
                        for item in entries
                        if isinstance(item, dict) and item.get("status", "active") == "active"
                    )
                    planned = sum(
                        1
                        for item in entries
                        if isinstance(item, dict) and item.get("status") == "planned"
                    )
                    return (
                        f"{source_path.as_posix()} ({key}): "
                        f"{active} active, {planned} planned ({len(entries)} total)."
                    )
    return f"Authoritative architecture and catalog state documented in {source_path.as_posix()}."


def _opt_int(raw: Any, default: int = 0) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else default


def _format_coverage(raw: Any) -> str:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return f"{float(raw):.1f}% coverage"
    return "coverage pending"


def render_coverage_badge(snapshot_path: Path = DEFAULT_PUBLIC_SNAPSHOT_PATH) -> str | None:
    """Build a verified Shields.io coverage badge from ``docs/public_snapshot.json``."""
    if not snapshot_path.is_file():
        return None
    try:
        data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    raw_ci = data.get("ci_surface") if isinstance(data, Mapping) else None
    cov = raw_ci.get("coverage_pct") if isinstance(raw_ci, Mapping) else None
    if not isinstance(cov, int | float) or isinstance(cov, bool):
        return None
    pct = float(cov)
    color = (
        "2ea44f"
        if pct >= _COV_GREEN_FLOOR
        else ("dfb317" if pct >= _COV_YELLOW_FLOOR else "lightgrey")
    )
    return (
        f"[![Coverage](https://img.shields.io/badge/Coverage-{pct:.1f}%25-{color}.svg)]"
        "(https://codecov.io/gh/markprovenzano/mprovenAI)"
    )


def summarize_public_snapshot(
    snapshot_path: Path = DEFAULT_PUBLIC_SNAPSHOT_PATH,
) -> str | None:
    """Build a concise live status line from ``docs/public_snapshot.json`` when present."""
    if not snapshot_path.is_file():
        return None
    try:
        data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, Mapping):
        return None
    raw_ci = data.get("ci_surface")
    ci: Mapping[str, Any] = raw_ci if isinstance(raw_ci, Mapping) else {}
    raw_counts = data.get("catalog_counts")
    counts: Mapping[str, Any] = raw_counts if isinstance(raw_counts, Mapping) else {}
    raw_ev = data.get("verified_eval_summary")
    ev: Mapping[str, Any] = raw_ev if isinstance(raw_ev, Mapping) else {}
    release_tag = str(data.get("release_tag") or "v0.1.0").strip()
    commit_sha = str(data.get("commit_sha") or "unknown").strip()
    active_gates = _opt_int(ci.get("deterministic_gate_count"))
    total_gates = _opt_int(counts.get("gates"), active_gates)
    unit_tests = _opt_int(ci.get("unit_test_count"))
    cov_text = _format_coverage(ci.get("coverage_pct"))
    gt_pass = _opt_int(ci.get("golden_trajectories_passed"))
    gt_total = _opt_int(ci.get("golden_trajectories_total"))
    gr_pass = _opt_int(ci.get("gate_ratchet_promotable"))
    gr_total = _opt_int(ci.get("gate_ratchet_total"))
    verified_runs = _opt_int(ev.get("verified_runs_total"))
    return (
        f"Derived from `{snapshot_path.as_posix()}` (`{release_tag}`, commit `{commit_sha}`): "
        f"{active_gates}/{total_gates} active gates, {unit_tests} unit tests, {cov_text}, "
        f"{gt_pass}/{gt_total} golden trajectories, "
        f"{gr_pass}/{gr_total} gate-ratchet canaries promotable, "
        f"{verified_runs:,} verified eval runs."
    )


def render_status_block(
    source_name: str,
    summary: str,
    *,
    snapshot_summary: str | None = None,
) -> str:
    """Render the marker-delimited derived status block for ``README.md``."""
    lines = [STATUS_START_MARKER, f"Derived from `{source_name}`: {summary}"]
    if snapshot_summary:
        lines.append(snapshot_summary)
    lines.append(STATUS_END_MARKER)
    return "\n".join(lines)


def _replace_marked_status(existing_text: str, status_block: str) -> str | None:
    """Replace the marked status block inside ``existing_text`` when both markers exist."""
    start_idx = existing_text.find(STATUS_START_MARKER)
    end_idx = existing_text.find(STATUS_END_MARKER)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        return None
    after_end = end_idx + len(STATUS_END_MARKER)
    return f"{existing_text[:start_idx]}{status_block}{existing_text[after_end:]}"


def write_target(
    target: Path,
    source_name: str,
    summary: str,
    *,
    snapshot_summary: str | None = None,
    coverage_badge: str | None = None,
) -> None:
    """Refresh the derived status block and coverage badge in-place, or write README template."""
    status_block = render_status_block(source_name, summary, snapshot_summary=snapshot_summary)
    if target.is_file():
        existing = target.read_text(encoding="utf-8")
        updated = _replace_marked_status(existing, status_block)
        if updated is not None:
            if coverage_badge and _COVERAGE_BADGE_RE.search(updated):
                updated = _COVERAGE_BADGE_RE.sub(coverage_badge, updated, count=1)
            target.write_text(updated, encoding="utf-8")
            return

    content = f"""# mprovenAI

Catalog-driven, RL-capable, stateless-leaning multi-model compute cloud spanning local GPU
and cloud pools where empirical telemetry and RL/ML calibration select the best models,
roles, skills, and tools per small slice inside deterministic zero-token gates.

## Current Status

{status_block}

## Quick Start (`.venv`)

```powershell
python -m venv .venv
.venv\\Scripts\\python.exe -m pip install -e . --group dev
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = "src"
.venv\\Scripts\\python.exe -m mprovenAI.harness.run_gates
.venv\\Scripts\\coverage.exe run -m unittest discover -s tests -v
.venv\\Scripts\\coverage.exe report -m --fail-under=80
.venv\\Scripts\\pre-commit.exe run --all-files
```

## Where Everything Lives

- `src/mprovenAI/` — core package (`harness/` adaptive loop and gates, pure `projection/`).
- `adapters/` — isolated transport, secret-store, and telemetry contracts outside core.
- `catalogs/` & `catalogs/schemas/` — strict Draft 2020-12 JSON catalogs (skills, models, routers,
  harnesses, gates, and modular roadmap).
- `docs/architecture.md` — enduring architecture specification.
- `GLOSSARY.md` — authoritative repository domain language.
- `HANDOFF.md` — compact cold-start handoff for fresh stateless sessions.
- `AGENTS.md` — workspace rules and balanced skill-scoping contract.
- `catalogs/roadmap.json` & GitHub Issues — modular roadmap source of truth.
"""
    target.write_text(content, encoding="utf-8")


def apply_reflection(
    source: str,
    target: str,
    action: str,
    *,
    snapshot_path: Path | None = DEFAULT_PUBLIC_SNAPSHOT_PATH,
) -> bool:
    """Apply a catalog action. Source and target come from catalogs/file_relationships.json."""
    if action != "reflect_status":
        return False
    source_path = Path(source)
    if not source_path.exists() and not iter_catalog_source_files(source_path):
        raise SystemExit(f"{source} not found")
    summary = summarize_catalog_status(source_path)
    snapshot_summary = (
        summarize_public_snapshot(snapshot_path) if snapshot_path is not None else None
    )
    coverage_badge = render_coverage_badge(snapshot_path) if snapshot_path is not None else None
    write_target(
        Path(target),
        source,
        summary,
        snapshot_summary=snapshot_summary,
        coverage_badge=coverage_badge,
    )
    print(f"Wrote {target}: {summary}")
    return True


def main() -> None:
    """Reflect status across all relationships registered in catalogs/file_relationships.json."""
    relationships = load_relationships()
    applied = 0
    for rel in relationships:
        source = str(rel.get("source", ""))
        action = str(rel.get("action", ""))
        for target in rel.get("targets", []):
            if apply_reflection(source, str(target), action):
                applied += 1
    if applied == 0:
        print("No reflection targets applied from catalog.")


if __name__ == "__main__":
    main()
