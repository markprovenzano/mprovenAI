"""Compact routing and slot-error lines for the plain-English model-check card."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from adapters.contracts import SecretResolver

from .namespace import live_model_check
from .prompt_assembly import assemble_workflow_preamble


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


def resolve_check_dependencies(
    models_catalog: Any,
    secrets_catalog: Mapping[str, Any] | None,
    secret_resolver: SecretResolver | None,
    *,
    load_json_catalog_fn: Any,
) -> tuple[Any, Mapping[str, Any], SecretResolver]:
    """Load default catalogs read-only and initialize the default secret resolver registry."""
    loaded_models = (
        models_catalog
        if models_catalog is not None
        else load_json_catalog_fn(live_model_check("DEFAULT_MODELS_CATALOG_PATH"))
    )
    loaded_secrets = (
        secrets_catalog
        if secrets_catalog is not None
        else load_json_catalog_fn(live_model_check("DEFAULT_SECRETS_CATALOG_PATH"))
    )
    active_resolver: SecretResolver = (
        secret_resolver
        if secret_resolver is not None
        else live_model_check("build_default_secret_resolver_registry")(
            secrets_catalog=loaded_secrets
        )
    )
    return loaded_models, loaded_secrets, active_resolver


def resolve_role_system_text(role: str, system_instruction: str | None) -> str:
    """Resolve explicit system instruction or affirmative default for ``role``."""
    if isinstance(system_instruction, str) and system_instruction.strip():
        return system_instruction.strip()
    instructions = live_model_check("DEFAULT_ROLE_SYSTEM_INSTRUCTIONS")
    base = instructions.get(role, instructions["drafter"])
    preamble = assemble_workflow_preamble(role)
    return f"{preamble}\n\n{base}" if preamble else base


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
