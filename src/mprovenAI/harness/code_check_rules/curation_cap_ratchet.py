"""Deterministic curation cap-ratchet gate preventing catalog, module, and knob cap-creep."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

_HARD_OPERATIONAL_CATALOG_LINES = 500
_HARD_MAX_FILE_LINES = 1000
_HARD_STATIC_KNOB_BASELINE = 49
_DEFAULT_CATALOG_LINE_CEILINGS: dict[str, int] = {
    "harnesses.json": 600,
    "meta.json": 900,
    "models.json": 700,
    "onboarding_presets.json": 800,
    "roadmap_completed.json": 700,
    "skills.json": 600,
}


def _pos_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return int(value)
    return None


def _non_neg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return int(value)
    return None


def _is_non_empty_mapping(value: Any) -> bool:
    return isinstance(value, Mapping) and len(value) > 0


def _extract_gate_by_id(gates: Any, check_id: str) -> Mapping[str, Any] | None:
    if not isinstance(gates, list):
        return None
    for gate in gates:
        if isinstance(gate, Mapping) and gate.get("check_id") == check_id:
            return gate
    return None


def _capped_int_field(
    raw: Mapping[str, Any],
    field: str,
    hard_ceiling: int,
    *,
    allow_zero: bool = False,
) -> tuple[int, list[str]]:
    parsed = _non_neg_int(raw.get(field)) if allow_zero else _pos_int(raw.get(field))
    if parsed is None:
        return hard_ceiling, []
    if parsed > hard_ceiling:
        return parsed, [
            f"curation_cap_ratchet_policy: {field} ({parsed}) exceeds locked ceiling {hard_ceiling}"
        ]
    return parsed, []


def _parse_catalog_overrides(raw: Mapping[str, Any]) -> tuple[dict[str, int], list[str]]:
    raw_overrides = raw.get("catalog_line_cap_ceilings")
    if not isinstance(raw_overrides, Mapping):
        return dict(_DEFAULT_CATALOG_LINE_CEILINGS), []
    overrides: dict[str, int] = {}
    findings: list[str] = []
    for name, val in raw_overrides.items():
        clean = str(name).strip()
        parsed = _pos_int(val)
        if not clean or parsed is None:
            continue
        overrides[clean] = parsed
        hard = _DEFAULT_CATALOG_LINE_CEILINGS.get(clean, _HARD_OPERATIONAL_CATALOG_LINES)
        if parsed > hard:
            findings.append(
                f"curation_cap_ratchet_policy: catalog_line_cap_ceilings[{clean!r}] "
                f"({parsed}) exceeds locked ceiling {hard}"
            )
    return overrides, findings


def _resolve_policy(
    explicit: Mapping[str, Any] | None, gates: Any
) -> tuple[int, dict[str, int], int, int, list[str]]:
    raw: Mapping[str, Any]
    if isinstance(explicit, Mapping):
        raw = explicit
    else:
        gate = _extract_gate_by_id(gates, "curation_cap_ratchet_gate")
        pol = gate.get("curation_cap_ratchet_policy") if isinstance(gate, Mapping) else None
        raw = pol if isinstance(pol, Mapping) else {}
    default_cat, err_cat = _capped_int_field(
        raw, "default_max_catalog_lines_ceiling", _HARD_OPERATIONAL_CATALOG_LINES
    )
    max_file, err_file = _capped_int_field(raw, "max_file_lines_ceiling", _HARD_MAX_FILE_LINES)
    knob_base, err_knob = _capped_int_field(
        raw, "static_knob_baseline_ceiling", _HARD_STATIC_KNOB_BASELINE, allow_zero=True
    )
    overrides, err_ov = _parse_catalog_overrides(raw)
    return default_cat, overrides, max_file, knob_base, [*err_cat, *err_file, *err_knob, *err_ov]


def _check_meta_caps(
    meta: Mapping[str, Any],
    default_cat: int,
    overrides: Mapping[str, int],
) -> list[str]:
    findings: list[str] = []
    if _is_non_empty_mapping(meta.get("grandfathered_catalog_line_caps")):
        findings.append(
            "catalogs/meta.json: grandfathered_catalog_line_caps must remain empty ({})"
        )
    registry = meta.get("catalog_registry")
    if not isinstance(registry, list) or not registry:
        return [*findings, "catalogs/meta.json: missing or empty catalog_registry"]
    for entry in registry:
        if not isinstance(entry, Mapping):
            continue
        cfile = str(entry.get("catalog_file") or "").strip()
        curation = entry.get("curation_policy")
        if not cfile or not isinstance(curation, Mapping):
            continue
        if _is_non_empty_mapping(curation.get("grandfathered_catalog_line_caps")):
            findings.append(
                f"catalogs/meta.json ({cfile}): grandfathered_catalog_line_caps must remain empty"
            )
        max_lines = _pos_int(curation.get("max_recommended_lines"))
        ceiling = overrides.get(cfile, default_cat)
        if max_lines is None:
            findings.append(f"catalogs/meta.json ({cfile}): missing positive max_recommended_lines")
        elif max_lines > ceiling:
            findings.append(
                f"catalogs/meta.json ({cfile}): max_recommended_lines ({max_lines}) exceeds "
                f"ratchet ceiling {ceiling}; shard or compact instead of inflating caps"
            )
    return findings


def _check_grandfathered_gate_maps(gates: list[Any]) -> list[str]:
    findings: list[str] = []
    for gate in gates:
        if not isinstance(gate, Mapping):
            continue
        cid = str(gate.get("check_id") or "<unknown>")
        if _is_non_empty_mapping(gate.get("grandfathered_line_caps")):
            findings.append(
                f"catalogs/gates.json ({cid}): grandfathered_line_caps must remain {{}}"
            )
        if _is_non_empty_mapping(gate.get("grandfathered_catalog_line_caps")):
            findings.append(
                f"catalogs/gates.json ({cid}): grandfathered_catalog_line_caps must remain {{}}"
            )
    return findings


def _check_gate_caps(gates: Any, max_file: int, knob_base: int) -> list[str]:
    if not isinstance(gates, list):
        return ["catalogs/gates.json: missing gates array"]
    findings = _check_grandfathered_gate_maps(gates)
    comp = _extract_gate_by_id(gates, "complexity_cap")
    if comp is None:
        findings.append("catalogs/gates.json: missing active complexity_cap gate")
    else:
        obs_file = _pos_int(comp.get("max_file_lines"))
        if obs_file is None or obs_file > max_file:
            findings.append(
                f"catalogs/gates.json (complexity_cap): max_file_lines ({obs_file}) exceeds "
                f"ratchet ceiling {max_file}"
            )
    knob_gate = _extract_gate_by_id(gates, "uncataloged_policy_cap_gate")
    if knob_gate is None:
        findings.append("catalogs/gates.json: missing active uncataloged_policy_cap_gate")
    else:
        knob_pol = knob_gate.get("static_knob_ratchet_policy")
        obs_base = (
            _non_neg_int(knob_pol.get("grandfathered_baseline_count"))
            if isinstance(knob_pol, Mapping)
            else None
        )
        if obs_base is None or obs_base > knob_base:
            findings.append(
                "catalogs/gates.json (uncataloged_policy_cap_gate): "
                f"grandfathered_baseline_count ({obs_base}) exceeds ratchet ceiling {knob_base}"
            )
    return findings


def curation_cap_ratchet_check(
    base_dir: Path = Path("."),
    *,
    policy: Mapping[str, Any] | None = None,
) -> list[str]:
    """Fail closed when catalog line caps, module line caps, or knob baselines inflate."""
    root = Path(base_dir)
    meta, meta_err = load_catalog_payload(root / "catalogs" / "meta.json")
    if meta_err is not None or not isinstance(meta, Mapping):
        return [f"curation_cap_ratchet_gate: {meta_err or 'unable to load catalogs/meta.json'}"]
    gates_doc, gates_err = load_catalog_payload(root / "catalogs" / "gates.json")
    if gates_err is not None or not isinstance(gates_doc, Mapping):
        return [f"curation_cap_ratchet_gate: {gates_err or 'unable to load catalogs/gates.json'}"]
    gates = gates_doc.get("gates")
    default_cat, overrides, max_file, knob_base, findings = _resolve_policy(policy, gates)
    findings.extend(_check_meta_caps(meta, default_cat, overrides))
    findings.extend(_check_gate_caps(gates, max_file, knob_base))
    return findings


__all__ = ["curation_cap_ratchet_check"]
