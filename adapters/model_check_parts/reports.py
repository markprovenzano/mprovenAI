"""Redacted model-check reports, ``--doctor`` summaries, payload assembly, and safe output paths."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.budget import format_budget_summary_lines
from adapters.contracts import ModelInvocationRequest
from adapters.onboarding_parts.provider_discovery import format_provider_discovery_line
from adapters.quota import attach_quota_status, format_quota_governor_lines
from adapters.quota_engine.report import format_quota_table
from adapters.quota_parts.compute_cloud import format_compute_cloud_bench
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.runtime_policy import redact_payload_values

from .constants import MAX_MODEL_CHECK_OUTPUT_CHARS
from .namespace import live_model_check

_STANDBY_REASONS = frozenset({"cold_start_reserve", "legacy_alias"})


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
    if request.top_k is not None:
        payload["top_k"] = request.top_k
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
    fault_class: str | None = None,
    fault_attribution: Mapping[str, Any] | None = None,
    output_path: Path | str | None = None,
) -> dict[str, Any]:
    """Populate redacted error details and optionally persist the report."""
    redact = live_model_check("_redact_raw_excerpt")
    report["status"] = "error"
    err_obj: dict[str, Any] = {
        "failure_id": failure_id,
        "status_code": status_code,
        "detail": redact(message),
    }
    if fault_class:
        err_obj["fault_class"] = str(fault_class).strip()
    report["error"] = err_obj
    if isinstance(fault_attribution, Mapping):
        report["fault_attribution"] = dict(fault_attribution)
    report["guidance"] = redact(guidance)
    attach_quota_status(report)
    report["saved_output_path"] = _write_json_report(report, output_path)
    return report


def _collapse(text: str, limit: int = 240) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return f"{clean[: limit - 3].rstrip()}..."


def _slot_id(slot: Any) -> str:
    if not isinstance(slot, Mapping):
        return "none"
    return str(slot.get("model_id") or "unknown").strip() or "unknown"


def _router_label(routing: Mapping[str, Any]) -> str:
    direct = str(routing.get("router_id") or "").strip()
    if direct:
        return direct
    drafter = routing.get("drafter")
    if isinstance(drafter, Mapping):
        nested = str(drafter.get("router_id") or "").strip()
        if nested:
            return nested
    return "catalog"


def routing_line(redacted: Mapping[str, Any]) -> str:
    """Return the one-line routing summary for a model-check card."""
    routing = redacted.get("routing")
    routing_map = routing if isinstance(routing, Mapping) else {}
    drafter = redacted.get("drafter")
    checker = redacted.get("mismatch_checker")
    if isinstance(drafter, Mapping):
        left, right = _slot_id(drafter), _slot_id(checker)
    else:
        left, right = _slot_id(redacted), "none"
    feedback = (
        "applied"
        if redacted.get("routing_feedback_applied") or routing_map.get("routing_feedback_applied")
        else "off"
    )
    cooldowns = "applied" if routing_map.get("quota_cooldowns_applied") else "none"
    router = _router_label(routing_map)
    return (
        f"Routing: {left} -> {right} | router={router} | "
        f"feedback={feedback} | cooldowns={cooldowns}"
    )


def _error_line(label: str, slot: Any) -> str | None:
    if not isinstance(slot, Mapping) or slot.get("status") != "error":
        return None
    error = slot.get("error")
    payload = error if isinstance(error, Mapping) else {}
    failure_id = str(payload.get("failure_id") or "error").strip() or "error"
    fault_class = str(payload.get("fault_class") or "").strip()
    tag = f"{failure_id} [{fault_class}]" if fault_class else failure_id
    detail = str(payload.get("detail") or slot.get("guidance") or "slot returned an error").strip()
    return f"{label} error: {tag} — {_collapse(detail)}"


def card_routing_and_errors(redacted: Mapping[str, Any]) -> list[str]:
    """Return the routing line plus drafter and checker error lines when a slot failed."""
    lines = [routing_line(redacted)]
    drafter = redacted.get("drafter")
    if isinstance(drafter, Mapping):
        if row := _error_line("Drafter", drafter):
            lines.append(row)
        if row := _error_line("Checker", redacted.get("mismatch_checker")):
            lines.append(row)
        return lines
    role = str(redacted.get("role") or "drafter")
    label = "Checker" if role == "mismatch_checker" else "Drafter"
    if row := _error_line(label, redacted):
        lines.append(row)
    return lines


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


def format_model_check_summary(
    report: Mapping[str, Any], *, max_excerpt_chars: int = 240, verbose: bool = False
) -> str:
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
    lines.extend(card_routing_and_errors(redacted))
    lines.extend(format_budget_summary_lines(redacted.get("budget_guardrails")))
    lines.extend(
        format_quota_governor_lines(redacted.get("quota_governor"), collapse_idle=not verbose)
    )
    lines.append("Run with --json for full redacted JSON output.")
    return "\n".join(lines)


def _clean_str_items(raw: Any) -> list[str]:
    """Extract trimmed non-blank strings from sequence ``raw`` preserving order."""
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _diag_index(slot_diagnostics: Any) -> dict[str, Mapping[str, Any]]:
    """Index ``slot_diagnostics`` mappings by ``model_id``."""
    if not isinstance(slot_diagnostics, Sequence) or isinstance(slot_diagnostics, str | bytes):
        return {}
    indexed: dict[str, Mapping[str, Any]] = {}
    for item in slot_diagnostics:
        if isinstance(item, Mapping):
            mid = str(item.get("model_id") or "").strip()
            if mid:
                indexed[mid] = item
    return indexed


def _slot_label(model_id: str, diag: Mapping[str, Any] | None) -> str:
    """Format ``model_id (upstream_model)`` when an upstream model is present."""
    upstream = str((diag or {}).get("upstream_model") or "").strip()
    if upstream and upstream != model_id:
        return f"{model_id} ({upstream})"
    return model_id


def _format_slot_list(slot_ids: Sequence[str], by_id: Mapping[str, Mapping[str, Any]]) -> str:
    """Format a comma-separated list of slots with optional upstream model labels."""
    if not slot_ids:
        return "none"
    return ", ".join(_slot_label(mid, by_id.get(mid)) for mid in slot_ids)


def _format_attention_slots(slot_diagnostics: Any) -> list[str]:
    """Collect active slots needing intervention, skipping paused, templates, and reserves."""
    if not isinstance(slot_diagnostics, Sequence) or isinstance(slot_diagnostics, str | bytes):
        return []
    flagged: list[str] = []
    for item in slot_diagnostics:
        if not isinstance(item, Mapping):
            continue
        model_id = str(item.get("model_id", "")).strip()
        reason = str(item.get("reason", "")).strip()
        status_reason = str(item.get("status_reason") or "").strip()
        if not model_id or item.get("health_status") == "healthy":
            continue
        if bool(item.get("paused")) or reason in {"endpoint unconfigured", "paused"}:
            continue
        if status_reason in _STANDBY_REASONS and reason.startswith("local offline"):
            continue
        label = _slot_label(model_id, item)
        flagged.append(f"{label} ({reason})" if reason else label)
    return flagged


def _observed_paused_error(
    mid: str, src: Mapping[str, Any], outcomes_map: Mapping[str, Any]
) -> tuple[int | None, str | None]:
    fb_row = outcomes_map.get(mid)
    row = fb_row if isinstance(fb_row, Mapping) else {}
    raw_code = src.get("last_http_status", row.get("last_http_status", row.get("status_code")))
    code = int(raw_code) if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
    raw_err = (
        src.get("last_error_reason")
        or row.get("last_error_reason")
        or row.get("failure_reason")
        or row.get("quarantine_reason")
    )
    err = str(raw_err).strip() if isinstance(raw_err, str) and raw_err.strip() else None
    return code, err


def _paused_entries(
    redacted: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    routing_feedback: Mapping[str, Any] | None = None,
) -> list[tuple[str, str, str, int | None, str | None]]:
    """Collect paused-slot metadata plus any recorded HTTP status or error reason."""
    fb = (
        routing_feedback
        if isinstance(routing_feedback, Mapping)
        else redacted.get("routing_feedback")
    )
    outcomes = fb.get("slot_outcomes") if isinstance(fb, Mapping) else None
    outcomes_map = outcomes if isinstance(outcomes, Mapping) else {}
    raw_details = redacted.get("paused_slot_details")
    if isinstance(raw_details, Sequence) and not isinstance(raw_details, str | bytes):
        entries = [
            (
                mid,
                str(d.get("upstream_model") or "").strip(),
                str(d.get("status_reason") or d.get("reason") or "paused").strip(),
                *_observed_paused_error(mid, d, outcomes_map),
            )
            for d in raw_details
            if isinstance(d, Mapping) and (mid := str(d.get("model_id") or "").strip())
        ]
        if entries:
            return entries
    return [
        (
            mid,
            str((diag := by_id.get(mid) or {}).get("upstream_model") or "").strip(),
            str(diag.get("status_reason") or diag.get("reason") or "paused").strip(),
            *_observed_paused_error(mid, diag, outcomes_map),
        )
        for mid in _clean_str_items(redacted.get("paused_slots"))
    ]


def _format_observed_error(code: int | None, err: str | None) -> str:
    if code is not None and err:
        if f"HTTP {code}" in err or f"http_{code}" in err.lower():
            return err
        return f"HTTP {code} ({err})"
    if code is not None:
        return f"HTTP {code}"
    return err or ""


def _format_paused_lines(
    redacted: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    *,
    show_paused: bool,
    routing_feedback: Mapping[str, Any] | None = None,
) -> list[str]:
    """Render collapsed paused-slot count + reason summary, or expanded details."""
    entries = _paused_entries(redacted, by_id, routing_feedback)
    if not entries:
        return ["Paused slots: none"]
    counts = Counter(reason for _mid, _up, reason, _code, _err in entries)
    breakdown = ", ".join(f"{reason}: {counts[reason]}" for reason in sorted(counts))
    header = f"Paused slots: {len(entries)} ({breakdown})"
    if not show_paused:
        return [f"{header} — pass --show-paused for details"]
    lines = [header]
    for mid, upstream, reason, code, err in entries:
        label = f"{mid} ({upstream})" if upstream and upstream != mid else mid
        observed = _format_observed_error(code, err)
        detail = f"{reason}; last observed: {observed}" if observed else reason
        lines.append(f"  - {label} [{detail}]")
    return lines


def _mapping_entries(raw: Any) -> list[Mapping[str, Any]]:
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return []
    return [item for item in raw if isinstance(item, Mapping)]


def _format_watchlist_entry(entry: Mapping[str, Any]) -> str:
    prov = str(entry.get("provider") or "provider")
    up = str(entry.get("upstream_model") or "model")
    probes = int(entry.get("consecutive_outage_probes") or 1)
    when = "due now" if entry.get("due_for_probe") else str(entry.get("next_probe_at_utc") or "")
    err = str(entry.get("last_error_reason") or entry.get("failure_reason") or "outage")
    return f"  - {prov}|{up} [probes={probes}, next={when}, reason={err}]"


def _format_watchlist_lines(redacted: Mapping[str, Any], *, show_watchlist: bool) -> list[str]:
    """Render concise outage watchlist count or expanded ``temporarily_unavailable`` entries."""
    wl = redacted.get("model_watchlist")
    if not isinstance(wl, Mapping):
        return []
    entries = _mapping_entries(wl.get("entries"))
    count = int(wl.get("count") or len(entries))
    if count <= 0:
        return ["Outage watchlist: none"] if show_watchlist else []
    due = int(wl.get("due_count") or sum(1 for e in entries if e.get("due_for_probe")))
    header = f"Outage watchlist: {count} temporarily_unavailable ({due} due for re-probe)"
    if not show_watchlist:
        return [f"{header} — pass --show-watchlist for details"]
    return [header, *(_format_watchlist_entry(e) for e in entries)]


def _format_deferred_entry(entry: Mapping[str, Any]) -> str:
    prov = str(entry.get("provider") or "provider")
    up = str(entry.get("upstream_model") or "model")
    mod = str(entry.get("modality") or "non_chat")
    harness = str(entry.get("required_harness") or f"{mod}_eval")
    return f"  - {prov}|{up} [modality={mod}, required_harness={harness}]"


def _format_deferred_lines(redacted: Mapping[str, Any], *, show_deferred: bool) -> list[str]:
    """Render concise deferred-modality holding pen counts or expanded modality breakdown."""
    deferred = redacted.get("deferred_modality_models")
    if not isinstance(deferred, Mapping):
        return []
    entries = _mapping_entries(deferred.get("entries"))
    count = int(deferred.get("count") or len(entries))
    if count <= 0:
        return ["Deferred modalities: none"] if show_deferred else []
    by_mod = deferred.get("by_modality")
    breakdown = (
        ", ".join(f"{m}={c}" for m, c in sorted(by_mod.items()))
        if isinstance(by_mod, Mapping) and by_mod
        else f"total={count}"
    )
    header = f"Deferred modalities: {count} parked ({breakdown})"
    if not show_deferred:
        return [f"{header} — pass --show-deferred for details"]
    return [header, *(_format_deferred_entry(e) for e in entries)]


def _format_watchlist_probe_lines(redacted: Mapping[str, Any]) -> list[str]:
    probes = redacted.get("watchlist_probes")
    if not isinstance(probes, Mapping):
        return []
    probed = int(probes.get("probed_count") or 0)
    grads = _mapping_entries(probes.get("graduated"))
    still = _mapping_entries(probes.get("still_unavailable"))
    skipped = _mapping_entries(probes.get("skipped"))
    if probed == 0 and not skipped:
        return []
    grad_names = ", ".join(f"{g.get('provider')}|{g.get('upstream_model')}" for g in grads[:4])
    suffix = f" [graduated: {grad_names}]" if grad_names else ""
    return [
        f"Watchlist recovery probes: {probed} probed, {len(grads)} graduated, "
        f"{len(still)} still unavailable, {len(skipped)} skipped{suffix}"
    ]


def _append_optional_views(
    lines: list[str],
    redacted: Mapping[str, Any],
    *,
    show_compute_cloud: bool,
    show_quota: bool,
    show_billing_gated: bool = False,
) -> None:
    if isinstance(unlock := redacted.get("billing_unlock"), Mapping):
        prov = str(unlock.get("provider") or "provider")
        cleared = int(unlock.get("cleared_rows") or 0)
        lines.append(f"Billing unlock ({prov}): cleared {cleared} tier_unavailable row(s)")
    if show_compute_cloud and isinstance(bench := redacted.get("compute_cloud_bench"), Mapping):
        lines.append(format_compute_cloud_bench(bench))
    if show_quota and isinstance(qpayload := redacted.get("quota_engine"), Mapping):
        lines.append(format_quota_table(qpayload, show_billing_gated=show_billing_gated))
    if (show_compute_cloud or show_quota) and not any("Catalogs mutated:" in ln for ln in lines):
        lines.append("Catalogs mutated: False")


def _append_doctor_extras(  # noqa: PLR0913
    lines: list[str],
    redacted: Mapping[str, Any],
    *,
    show_discovered: bool,
    show_compute_cloud: bool,
    show_quota: bool,
    show_billing_gated: bool = False,
) -> None:
    if disc_line := format_provider_discovery_line(
        redacted.get("provider_model_discovery"), show_discovered=show_discovered
    ):
        lines.append(disc_line)
    if ctx_advisory := str(redacted.get("ollama_context_advisory") or "").strip():
        lines.append(ctx_advisory)
    if next_steps := _clean_str_items(redacted.get("next_steps")):
        lines.append(f"Next steps: {next_steps[0]}")
    if saved := str(redacted.get("saved_output_path") or "").strip():
        lines.append(f"Saved report: {saved}")
    _append_optional_views(
        lines,
        redacted,
        show_compute_cloud=show_compute_cloud,
        show_quota=show_quota,
        show_billing_gated=show_billing_gated,
    )


def format_doctor_summary(  # noqa: PLR0913
    report: Mapping[str, Any],
    *,
    show_paused: bool = False,
    show_watchlist: bool = False,
    show_deferred: bool = False,
    show_discovered: bool = False,
    show_compute_cloud: bool = False,
    show_quota: bool = False,
    show_billing_gated: bool = False,
    routing_feedback: Mapping[str, Any] | None = None,
) -> str:
    """Render a concise, secret/PII-redacted plain-English ``--doctor`` summary card."""
    redacted = dict(redact_payload_values(report, redact_pii=True))
    by_id = _diag_index(redacted.get("slot_diagnostics"))
    discovered = _clean_str_items(redacted.get("discovered_local_models"))
    attention = _format_attention_slots(redacted.get("slot_diagnostics"))
    ready_local = _format_slot_list(_clean_str_items(redacted.get("ready_local_slots")), by_id)
    ready_cloud = _format_slot_list(_clean_str_items(redacted.get("ready_cloud_slots")), by_id)
    lines = [
        "=== mprovenAI Runtime Doctor Summary ===",
        f"Status: {str(redacted.get('status', 'unknown'))}",
        f"Default secret backend: {str(redacted.get('default_secret_backend') or 'none')}",
        f"Ready local slots: {ready_local}",
        f"Discovered local models: {', '.join(discovered) if discovered else 'none'}",
        f"Ready cloud slots: {ready_cloud}",
        *_format_paused_lines(
            redacted, by_id, show_paused=show_paused, routing_feedback=routing_feedback
        ),
        *_format_watchlist_lines(redacted, show_watchlist=show_watchlist),
        *_format_watchlist_probe_lines(redacted),
        *_format_deferred_lines(redacted, show_deferred=show_deferred),
        f"Slots needing attention: {', '.join(attention) if attention else 'none'}",
    ]
    _append_doctor_extras(
        lines,
        redacted,
        show_discovered=show_discovered,
        show_compute_cloud=show_compute_cloud,
        show_quota=show_quota,
        show_billing_gated=show_billing_gated,
    )
    lines.append("Run with --json for full redacted diagnostics and usage_snapshot.")
    return "\n".join(lines)


__all__ = [
    "card_routing_and_errors",
    "format_doctor_summary",
    "format_model_check_summary",
    "routing_line",
]
