"""Redacted model-check reports, payload assembly, and safe output paths."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.contracts import ModelInvocationRequest
from adapters.quota import attach_quota_status, format_quota_governor_lines
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

from .constants import MAX_MODEL_CHECK_OUTPUT_CHARS
from .namespace import live_model_check


def _load_json_catalog(path: Path) -> dict[str, Any]:
    """Read a single-file or domain-sharded JSON catalog mapping without mutating it."""
    loaded, err = load_catalog_payload(path)
    if err is not None or loaded is None:
        raise ValueError(err or f"expected JSON object at root of {path}")
    return loaded


def _load_optional_json_catalog(path: Path) -> dict[str, Any] | None:
    """Read a single-file or domain-sharded JSON catalog when present, else return None."""
    loaded, err = load_catalog_payload(path)
    return loaded if err is None else None


def _redact_model_text(text: str, *, max_chars: int = MAX_MODEL_CHECK_OUTPUT_CHARS) -> str:
    """Redact secret-like patterns from output text while preserving readable length."""
    redacted = live_model_check("_SECRET_LIKE_RE").sub(
        live_model_check("REDACTED_SECRET_PLACEHOLDER"), text
    )
    if len(redacted) <= max_chars:
        return redacted
    return f"{redacted[:max_chars]}..."


def _ensure_safe_output_path(output_path: Path | str, *, catalogs_dir: Path | None = None) -> Path:
    """Resolve ``output_path`` and block accidental writes inside ``catalogs/``."""
    path_cls = live_model_check("Path")
    target = path_cls(output_path).resolve()
    protected = (catalogs_dir or path_cls("catalogs")).resolve()
    if target == protected or protected in target.parents:
        raise ValueError(
            f"output_path {str(output_path)!r} resides inside protected catalogs directory; "
            "write structured model-check reports outside catalogs/."
        )
    return target


def _write_json_report(
    report: Mapping[str, Any],
    output_path: Path | str | None,
) -> str | None:
    """Persist a redacted structured report outside ``catalogs/`` when ``output_path`` is set."""
    if output_path is None:
        return None
    safe_path = _ensure_safe_output_path(output_path)
    safe_path.parent.mkdir(parents=True, exist_ok=True)
    payload = live_model_check("json").dumps(report, indent=2, sort_keys=True) + "\n"
    safe_path.write_text(payload, encoding="utf-8")
    return str(safe_path)


def _compose_user_message(prompt: str, input_text: str) -> str:
    """Combine operator prompt and optional input text cleanly."""
    clean_prompt = prompt.strip()
    clean_input = input_text.strip()
    if clean_prompt and clean_input:
        return f"{clean_prompt}\n\nInput:\n{clean_input}"
    return clean_prompt or clean_input


def _try_parse_json_object(text: str) -> dict[str, Any] | None:
    """Parse ``text`` as a JSON object when possible, returning None for natural text."""
    json_mod = live_model_check("json")
    cleaned = live_model_check("_strip_json_fence")(text)
    if not cleaned.startswith("{"):
        return None
    try:
        parsed = json_mod.loads(cleaned)
    except json_mod.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _build_check_payload(
    request: ModelInvocationRequest,
    *,
    system_text: str,
    user_message: str,
    expect_json: bool,
) -> dict[str, Any]:
    """Build an OpenAI-compatible chat payload for free-form or JSON model checks."""
    payload: dict[str, Any] = {
        "model": request.effective_model_name,
        "messages": [
            {"role": "system", "content": system_text},
            {"role": "user", "content": user_message},
        ],
        "temperature": request.temperature,
        "top_p": request.top_p,
        "max_tokens": request.max_output_tokens,
    }
    if request.stop_sequences:
        payload["stop"] = list(request.stop_sequences)
    if expect_json:
        payload["response_format"] = {"type": "json_object"}
    return payload


def _estimate_cost(request: ModelInvocationRequest, in_tokens: int, out_tokens: int) -> float:
    """Compute estimated USD spend from catalog rates on ``request``."""
    cost = (
        in_tokens * max(0.0, request.cost_per_1m_input)
        + out_tokens * max(0.0, request.cost_per_1m_output)
    ) / live_model_check("TOKENS_PER_MILLION")
    return round(cost, 8)


def _base_report(
    slot: Mapping[str, Any],
    *,
    role: str,
    probe: Mapping[str, Any] | None,
    request_url: str | None,
) -> dict[str, Any]:
    """Build the common metadata envelope for a structured model-check report."""
    labels = slot.get("capability_labels")
    return {
        "status": "ok",
        "role": role,
        "model_id": str(slot.get("model_id", "")),
        "provider": str(slot.get("provider", "")),
        "adapter_type": str(slot.get("adapter_type", "")),
        "upstream_model": slot.get("upstream_model"),
        "endpoint_url": slot.get("endpoint_url"),
        "request_url": request_url,
        "delegation_tier": slot.get("delegation_tier"),
        "capability_labels": dict(labels) if isinstance(labels, Mapping) else {},
        "probe": dict(probe) if isinstance(probe, Mapping) else None,
        "output_text": "",
        "parsed_json": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "latency_ms": 0,
        "estimated_cost_usd": 0.0,
        "error": None,
        "guidance": "",
        "saved_output_path": None,
        "catalogs_mutated": False,
    }


def _finalize_error_report(  # noqa: PLR0913
    report: dict[str, Any],
    *,
    message: str,
    guidance: str,
    failure_id: str = "model_unavailable",
    status_code: int | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Populate redacted error details and optionally persist the report."""
    redact = live_model_check("_redact_raw_excerpt")
    report["status"] = "error"
    report["error"] = {
        "failure_id": failure_id,
        "status_code": status_code,
        "detail": redact(message),
    }
    report["guidance"] = redact(guidance)
    attach_quota_status(report)
    report["saved_output_path"] = _write_json_report(report, output_path)
    return report


def _clean_str_items(raw: Any) -> list[str]:
    """Extract trimmed non-blank strings from sequence ``raw`` preserving order."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _format_attention_slots(slot_diagnostics: Any) -> list[str]:
    """Collect non-template slots needing attention (excluding unconfigured templates)."""
    if not isinstance(slot_diagnostics, Sequence) or isinstance(slot_diagnostics, str | bytes):
        return []
    flagged: list[str] = []
    for item in slot_diagnostics:
        if not isinstance(item, Mapping):
            continue
        model_id = str(item.get("model_id", "")).strip()
        reason = str(item.get("reason", "")).strip()
        if not model_id or item.get("health_status") == "healthy":
            continue
        if bool(item.get("paused")) or reason in {"endpoint unconfigured", "paused"}:
            continue
        flagged.append(f"{model_id} ({reason})" if reason else model_id)
    return flagged


def format_doctor_summary(report: Mapping[str, Any]) -> str:
    """Render a concise, secret/PII-redacted plain-English ``--doctor`` summary card."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    status = str(redacted.get("status", "unknown"))
    backend = str(redacted.get("default_secret_backend") or "none")
    ready_local = _clean_str_items(redacted.get("ready_local_slots"))
    discovered = _clean_str_items(redacted.get("discovered_local_models"))
    ready_cloud = _clean_str_items(redacted.get("ready_cloud_slots"))
    paused = _clean_str_items(redacted.get("paused_slots"))
    attention = _format_attention_slots(redacted.get("slot_diagnostics"))
    next_steps = _clean_str_items(redacted.get("next_steps"))
    lines = [
        "=== mprovenAI Runtime Doctor Summary ===",
        f"Status: {status}",
        f"Default secret backend: {backend}",
        f"Ready local slots: {', '.join(ready_local) if ready_local else 'none'}",
        f"Discovered local models: {', '.join(discovered) if discovered else 'none'}",
        f"Ready cloud slots: {', '.join(ready_cloud) if ready_cloud else 'none'}",
        f"Paused slots: {', '.join(paused) if paused else 'none'}",
        f"Slots needing attention: {', '.join(attention) if attention else 'none'}",
    ]
    if next_steps:
        lines.append(f"Next steps: {' '.join(next_steps)}")
    if saved := str(redacted.get("saved_output_path") or "").strip():
        lines.append(f"Saved report: {saved}")
    lines.append("Run with --json for full redacted diagnostics and usage_snapshot.")
    return "\n".join(lines)


def _collapse_excerpt(raw: Any, max_chars: int) -> str:
    """Normalize whitespace and bound ``raw`` text to ``max_chars`` characters."""
    clean = " ".join(str(raw or "").split())
    if not clean:
        return "(empty)"
    if len(clean) <= max_chars:
        return clean
    return f"{clean[: max(0, max_chars - 3)].rstrip()}..."


def _format_slot_brief(slot_report: Any) -> str:
    """Render slot ID, upstream model, status, latency, tokens, and cost on one line."""
    if not isinstance(slot_report, Mapping):
        return "not executed"
    slot_id = str(slot_report.get("model_id") or "unknown").strip()
    upstream = str(slot_report.get("upstream_model") or "").strip()
    label = f"{slot_id} ({upstream})" if upstream else slot_id
    status = str(slot_report.get("status", "unknown"))
    lat = int(slot_report.get("latency_ms", 0) or 0)
    in_tok = int(slot_report.get("input_tokens", 0) or 0)
    out_tok = int(slot_report.get("output_tokens", 0) or 0)
    cost = float(slot_report.get("estimated_cost_usd", 0.0) or 0.0)
    return f"{label} — {status}, {lat}ms, {in_tok}in/{out_tok}out tok, ${cost:.4f}"


def _extract_summary_line(redacted: Mapping[str, Any]) -> str:
    """Pick the clearest plain-English summary, guidance, or error detail from ``redacted``."""
    for key in ("agreement_summary", "guidance"):
        if text := str(redacted.get(key) or "").strip():
            return text
    for source in (redacted, redacted.get("drafter"), redacted.get("mismatch_checker")):
        if not isinstance(source, Mapping):
            continue
        err = source.get("error")
        if isinstance(err, Mapping) and (
            detail := str(err.get("detail") or err.get("message") or "").strip()
        ):
            return detail
        if guide := str(source.get("guidance") or "").strip():
            return guide
    return "Model check completed."


def _format_gates_line(gates: Any) -> str | None:
    """Format deterministic gate pass/hit counts and hit gate IDs when present."""
    if not isinstance(gates, Mapping):
        return None
    state = "passed" if gates.get("passed") else "blocked"
    hit_count = int(gates.get("hit_count", 0) or 0)
    raw_hits = gates.get("hits")
    hit_ids = [
        str(item["gate_id"]).strip()
        for item in (raw_hits if isinstance(raw_hits, Sequence) else ())
        if isinstance(item, Mapping) and str(item.get("gate_id", "")).strip()
    ]
    suffix = f": {', '.join(hit_ids)}" if hit_ids else ""
    return f"Gates: {state} ({hit_count} hit(s){suffix})"


def _format_totals_line(redacted: Mapping[str, Any]) -> str | None:
    """Format combined latency, token totals, and USD cost for multi-role runs."""
    metrics = redacted.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    lat = int(metrics.get("total_latency_ms", 0) or 0)
    in_tok = int(metrics.get("input_tokens", 0) or 0)
    out_tok = int(metrics.get("output_tokens", 0) or 0)
    cost = float(metrics.get("estimated_cost_usd", 0.0) or 0.0)
    return f"Totals: {lat}ms, {in_tok + out_tok} tok ({in_tok}in/{out_tok}out), ${cost:.4f}"


def format_model_check_summary(report: Mapping[str, Any], *, max_excerpt_chars: int = 240) -> str:
    """Render a concise, secret/PII-redacted plain-English model-check summary card."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    status = str(redacted.get("status", "unknown"))
    agreement = str(redacted.get("agreement_status") or "").strip()
    status_line = f"Status: {status} (agreement: {agreement})" if agreement else f"Status: {status}"
    lines = [
        "=== mprovenAI Model Check Summary ===",
        status_line,
        f"Summary: {_extract_summary_line(redacted)}",
    ]
    if isinstance(redacted.get("drafter"), Mapping):
        drafter = redacted["drafter"]
        lines.append(f"Drafter: {_format_slot_brief(drafter)}")
        lines.append(f"Checker: {_format_slot_brief(redacted.get('mismatch_checker'))}")
        excerpt_source = drafter.get("output_text")
    else:
        role = str(redacted.get("role") or "drafter")
        lines.append(f"Slot ({role}): {_format_slot_brief(redacted)}")
        excerpt_source = redacted.get("output_text")
    if totals_line := _format_totals_line(redacted):
        lines.append(totals_line)
    if gates_line := _format_gates_line(redacted.get("gates")):
        lines.append(gates_line)
    lines.append(f"Draft excerpt: {_collapse_excerpt(excerpt_source, max_excerpt_chars)}")
    if saved := str(redacted.get("saved_output_path") or "").strip():
        lines.append(f"Saved report: {saved}")
    if traj := str(redacted.get("trajectory_log_path") or "").strip():
        lines.append(f"Trajectory log: {traj}")
    routing_map = redacted.get("routing")
    fb_applied = bool(
        redacted.get("routing_feedback_applied")
        or (isinstance(routing_map, Mapping) and routing_map.get("routing_feedback_applied"))
    )
    if fb_applied:
        lines.append("Routing feedback: applied")
    lines.extend(format_quota_governor_lines(redacted.get("quota_governor")))
    lines.append("Run with --json for full redacted JSON output.")
    return "\n".join(lines)
