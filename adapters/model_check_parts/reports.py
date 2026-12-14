"""Redacted model-check reports, payload assembly, and safe output paths."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.contracts import ModelInvocationRequest
from mprovenAI.harness.catalog_hygiene import load_catalog_payload

from .constants import MAX_MODEL_CHECK_OUTPUT_CHARS
from .namespace import live_model_check


def _load_json_catalog(path: Path) -> dict[str, Any]:
    """Read a single-file or domain-sharded JSON catalog mapping without mutating it."""
    loaded, err = load_catalog_payload(path)
    if err is not None or loaded is None:
        raise ValueError(err or f"expected JSON object at root of {path}")
    return loaded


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
    report["saved_output_path"] = _write_json_report(report, output_path)
    return report
