"""Deterministic license-fit, security-fit, and planned-tool synthesis for OSS scouting."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from adapters.sandbox import scan_untrusted_output
from mprovenAI.harness.gates import negative_framing_detector, stateful_drift_detector
from mprovenAI.harness.runtime_policy import redact_payload_values, scan_payload_sensitive_data

APPROVED_OSS_LICENSES: frozenset[str] = frozenset(
    {
        "0BSD",
        "Apache-2.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BSL-1.0",
        "CC0-1.0",
        "ISC",
        "MIT",
        "MPL-2.0",
        "PSF-2.0",
        "Unlicense",
        "Zlib",
    }
)
REVIEW_OSS_LICENSES: frozenset[str] = frozenset(
    {"CDDL-1.0", "EPL-2.0", "EUPL-1.2", "LGPL-2.1", "LGPL-2.1-only", "LGPL-3.0", "LGPL-3.0-only"}
)
_APPROVED_LOWER: dict[str, str] = {lic.lower(): lic for lic in APPROVED_OSS_LICENSES}
_REVIEW_LOWER: dict[str, str] = {lic.lower(): lic for lic in REVIEW_OSS_LICENSES}
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_RISKY_INSTALL_RE = re.compile(
    r"(?:\b(?:curl|wget)\b[^\n|]{0,120}\|\s*(?:ba)?sh\b"
    r"|\bsubprocess\.(?:run|Popen|call)\s*\([^)]*shell\s*=\s*True"
    r"|\bos\.system\s*\(|\beval\s*\()",
    re.IGNORECASE,
)
_VALID_ADAPTER_TYPES: frozenset[str] = frozenset(
    {"cli", "python_library", "mcp_server", "github_action", "http_api", "container"}
)
_VALID_MUTABILITY: frozenset[str] = frozenset({"read_only", "write", "destructive"})
_VALID_SOURCE_KINDS: frozenset[str] = frozenset(
    {"github_repo", "google_research_notebook", "legacy_pattern", "oss_manifest"}
)


def _slugify_tool_id(raw: str) -> str:
    cleaned = _SLUG_RE.sub("-", raw.strip().lower()).strip("-")
    return cleaned[:64] or "oss-candidate-tool"


def assess_license_fit(raw_license: str | None) -> tuple[str, str, str]:
    """Classify SPDX license fit into ``approved``, ``review_required``, or ``blocked``."""
    cleaned = str(raw_license or "").strip()
    if not cleaned or cleaned.upper() in {"NONE", "NOASSERTION", "UNKNOWN", "PROPRIETARY"}:
        return "blocked", "UNKNOWN", "License identifier is absent or unverified."
    low = cleaned.lower()
    if low in _APPROVED_LOWER:
        canonical = _APPROVED_LOWER[low]
        return "approved", canonical, f"Permissive SPDX license {canonical} clears adoption policy."
    if low in _REVIEW_LOWER:
        canonical = _REVIEW_LOWER[low]
        return (
            "review_required",
            canonical,
            f"Weak copyleft license {canonical} requires explicit legal boundary review.",
        )
    return (
        "blocked",
        cleaned,
        f"License {cleaned} sits outside the approved permissive SPDX compatibility set.",
    )


def _collect_untrusted_text(candidate: Mapping[str, Any]) -> str:
    parts = [
        str(candidate.get("title") or ""),
        str(candidate.get("description") or ""),
        str(candidate.get("readme_excerpt") or ""),
        str(candidate.get("pattern_summary") or ""),
        str(candidate.get("install_hint") or ""),
    ]
    return "\n".join(part.strip() for part in parts if part and part.strip())


def assess_security_fit(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate prompt-injection, secret hygiene, provenance, and supply-chain security fit."""
    source_ref = str(candidate.get("source_ref") or candidate.get("repo_url") or "").strip()
    untrusted_blob = _collect_untrusted_text(candidate)
    scan = scan_untrusted_output(untrusted_blob, source=f"oss_scout:{source_ref or 'candidate'}")
    sensitive_hits = sorted(set(scan_payload_sensitive_data(candidate, check_pii=True)))

    blocking_findings: list[str] = []
    review_findings: list[str] = []
    if not scan.get("safe", False):
        cats = ", ".join(str(c) for c in (scan.get("categories") or ()))
        blocking_findings.append(f"untrusted metadata flagged prompt-injection patterns ({cats})")
    install_hint = str(candidate.get("install_hint") or "")
    if _RISKY_INSTALL_RE.search(install_hint):
        blocking_findings.append("install_hint contains unsafe shell or dynamic execution pattern")
    if candidate.get("archived") is True or candidate.get("disabled") is True:
        blocking_findings.append("upstream repository is archived or disabled")
    if sensitive_hits:
        review_findings.append(
            f"source metadata required secret/PII redaction ({', '.join(sensitive_hits)})"
        )
    if not source_ref:
        review_findings.append("provenance source_ref or repo_url is absent")
    if candidate.get("requires_network") is True and candidate.get("supports_offline") is False:
        review_findings.append("candidate requires network egress behind adapter isolation")

    if blocking_findings:
        fit = "blocked"
    elif review_findings:
        fit = "review_required"
    else:
        fit = "approved"
    return {
        "security_fit": fit,
        "blocking_findings": blocking_findings,
        "review_findings": review_findings,
        "untrusted_scan": {
            "safe": bool(scan.get("safe", False)),
            "threat_count": int(scan.get("threat_count") or 0),
            "categories": list(scan.get("categories") or ()),
        },
        "redacted_sensitive_types": sensitive_hits,
    }


def _safe_description(candidate: Mapping[str, Any], tool_id: str, canonical_license: str) -> str:
    raw = str(candidate.get("description") or candidate.get("pattern_summary") or "").strip()
    if raw and not negative_framing_detector(raw) and not stateful_drift_detector(raw):
        return raw[:240]
    return (
        f"Scouted open-source adapter candidate {tool_id} ({canonical_license}) staged for "
        "isolated wrapper evaluation behind adapters/."
    )


def synthesize_planned_tool_candidate(
    candidate: Mapping[str, Any], *, canonical_license: str
) -> dict[str, Any]:
    """Synthesize a strict Draft 2020-12 ``planned`` tool entry for ``catalogs/tools.json``."""
    raw_id = str(
        candidate.get("tool_id")
        or candidate.get("repo")
        or candidate.get("title")
        or "oss-candidate"
    )
    tool_id = _slugify_tool_id(raw_id.rsplit("/", 1)[-1])
    category = _slugify_tool_id(str(candidate.get("category") or "oss_adapter")).replace("-", "_")
    raw_adapter = str(candidate.get("adapter_type") or "python_library").strip().lower()
    adapter_type = raw_adapter if raw_adapter in _VALID_ADAPTER_TYPES else "python_library"
    raw_mut = str(candidate.get("mutability") or "read_only").strip().lower()
    mutability = raw_mut if raw_mut in _VALID_MUTABILITY else "read_only"
    source_ref = str(candidate.get("source_ref") or candidate.get("repo_url") or tool_id).strip()
    install_hint = str(candidate.get("install_hint") or "").strip() or (
        f"Wrap verified pattern from {source_ref} behind an isolated module under adapters/."
    )
    raw_tags = candidate.get("capability_tags")
    tags = (
        [str(t).strip() for t in raw_tags if str(t).strip()]
        if isinstance(raw_tags, list)
        else ["oss_scout_candidate", category]
    )
    mcp_server = (
        str(candidate.get("mcp_server") or f"{tool_id}_mcp").strip()
        if adapter_type == "mcp_server"
        else None
    )
    return {
        "tool_id": tool_id,
        "category": category,
        "adapter_type": adapter_type,
        "mcp_server": mcp_server,
        "input_schema": {"type": "object", "properties": {"input": {"type": "string"}}},
        "output_schema": {"type": "object", "properties": {"status": {"type": "string"}}},
        "return_truncation_limit": 8192,
        "mutability": mutability,
        "reversible": mutability != "destructive",
        "requires_confirmation": mutability != "read_only",
        "timeout_ms": 30000,
        "retry_policy": {"max_retries": 0, "backoff_strategy": "none", "base_delay_ms": 0},
        "cacheable": mutability == "read_only",
        "supports_offline": bool(candidate.get("supports_offline", True)),
        "license": canonical_license,
        "install_hint": install_hint[:200],
        "capability_tags": sorted(set(tags)),
        "secret_ref": None,
        "delegation_tier": "specialized_tool",
        "rate_limit": {"requests_per_minute": 0, "burst_limit": 0},
        "status": "planned",
        "description": _safe_description(candidate, tool_id, canonical_license),
    }


def evaluate_oss_candidate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Record license fit, security fit, adoption decision, and planned tool proposal."""
    raw_kind = str(candidate.get("source_kind") or "oss_manifest").strip().lower()
    source_kind = raw_kind if raw_kind in _VALID_SOURCE_KINDS else "oss_manifest"
    lic_fit, canonical_license, lic_reason = assess_license_fit(str(candidate.get("license") or ""))
    sec = assess_security_fit(candidate)
    sec_fit = str(sec["security_fit"])

    if lic_fit == "blocked" or sec_fit == "blocked":
        decision = "reject"
    elif lic_fit == "review_required" or sec_fit == "review_required":
        decision = "review_required"
    else:
        decision = "adopt_behind_adapter"

    proposed_tool = (
        synthesize_planned_tool_candidate(candidate, canonical_license=canonical_license)
        if decision == "adopt_behind_adapter"
        else None
    )
    record: dict[str, Any] = {
        "candidate_id": _slugify_tool_id(
            str(candidate.get("tool_id") or candidate.get("repo") or candidate.get("title") or "")
        ),
        "title": str(candidate.get("title") or candidate.get("repo") or "OSS Candidate").strip(),
        "source_kind": source_kind,
        "source_ref": str(candidate.get("source_ref") or candidate.get("repo_url") or "").strip(),
        "license": canonical_license,
        "license_fit": lic_fit,
        "license_rationale": lic_reason,
        "security_fit": sec_fit,
        "security_blocking_findings": sec["blocking_findings"],
        "security_review_findings": sec["review_findings"],
        "untrusted_scan": sec["untrusted_scan"],
        "adoption_decision": decision,
        "adapter_boundary_target": (
            f"adapters/ + catalogs/tools.json ({proposed_tool['tool_id']})"
            if proposed_tool is not None
            else None
        ),
        "proposed_tool_entry": proposed_tool,
    }
    return dict(redact_payload_values(record, redact_pii=True))


__all__ = [
    "APPROVED_OSS_LICENSES",
    "REVIEW_OSS_LICENSES",
    "assess_license_fit",
    "assess_security_fit",
    "evaluate_oss_candidate",
    "synthesize_planned_tool_candidate",
]
