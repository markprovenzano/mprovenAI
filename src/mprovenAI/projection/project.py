"""Pure Ledger-to-context projection with explicit interfaces.

Projects only the minimal Ledger slice required for the current microstep so
stateless agents receive deterministic prompts free of raw history fields.
Skill metadata, input-format slice configs from ``catalogs/input_formats.json``,
retry diagnostics, and text redactors enter solely through explicit caller-supplied
interfaces with zero file I/O or network access.
"""

from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from typing import Any

LEDGER_SLICE_FIELDS: tuple[str, ...] = (
    "phase",
    "open_questions",
    "artifacts",
    "attempt_counts",
)

RETRY_CONTEXT_FIELDS: tuple[str, ...] = (
    "attempt",
    "previous_error",
    "failure_ids",
    "input_format_id",
    "retry_policy_id",
)

CHARS_PER_TOKEN_ESTIMATE = 4
MIN_TRUNCATED_PREFIX_CHARS = 4

SkillLoader = Callable[[str], str]
TextRedactor = Callable[[str], str]


def estimate_token_count(text: str) -> int:
    """Return a deterministic token-count estimate for ``text``."""
    if not text:
        return 0
    return max(1, (len(text) + CHARS_PER_TOKEN_ESTIMATE - 1) // CHARS_PER_TOKEN_ESTIMATE)


def _positive_int_or_none(value: Any) -> int | None:
    """Return a positive integer excluding booleans, or None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def _filter_ledger_fields(fields: Sequence[str]) -> tuple[str, ...]:
    """Filter requested field names strictly to ``LEDGER_SLICE_FIELDS`` preserving order."""
    allowed = set(LEDGER_SLICE_FIELDS)
    filtered = [name for name in fields if isinstance(name, str) and name in allowed]
    return tuple(dict.fromkeys(filtered))


def resolve_slice_config(
    input_format: Mapping[str, Any] | None,
    *,
    fallback_fields: Sequence[str] = ("phase",),
) -> dict[str, Any]:
    """Normalize an optional ``catalogs/input_formats.json`` entry into projection bounds."""
    if not isinstance(input_format, Mapping):
        return {
            "format_id": None,
            "allowed_ledger_fields": _filter_ledger_fields(fallback_fields),
            "serialization": "json",
            "hydration_strategy": "whitelisted_fields_only",
            "max_context_tokens": None,
            "max_list_items": None,
            "truncation_policy": "tail_summary",
            "include_retry_context": True,
            "redact_secrets": True,
            "strip_comments": False,
        }

    raw_fields = input_format.get("allowed_ledger_fields")
    fields = (
        _filter_ledger_fields(raw_fields)
        if isinstance(raw_fields, Sequence) and not isinstance(raw_fields, str | bytes)
        else _filter_ledger_fields(fallback_fields)
    )
    hydration = str(input_format.get("hydration_strategy", "whitelisted_fields_only")).strip()
    include_retry = (
        bool(input_format["include_retry_context"])
        if isinstance(input_format.get("include_retry_context"), bool)
        else hydration == "ledger_plus_error_trace"
    )
    raw_id = input_format.get("format_id")
    format_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None
    return {
        "format_id": format_id,
        "allowed_ledger_fields": fields,
        "serialization": str(input_format.get("serialization", "json")).strip() or "json",
        "hydration_strategy": hydration or "whitelisted_fields_only",
        "max_context_tokens": _positive_int_or_none(input_format.get("max_context_tokens")),
        "max_list_items": _positive_int_or_none(input_format.get("max_list_items")),
        "truncation_policy": (
            str(input_format.get("truncation_policy", "tail_summary")).strip() or "tail_summary"
        ),
        "include_retry_context": include_retry,
        "redact_secrets": bool(input_format.get("redact_secrets", True)),
        "strip_comments": bool(input_format.get("strip_comments", False)),
    }


def _clean_text(
    text: str,
    *,
    redactor: TextRedactor | None,
    strip_comments: bool,
) -> str:
    """Apply optional pure comment stripping and caller-supplied redaction to ``text``."""
    cleaned = text
    if strip_comments and "\n" in cleaned:
        kept = [line for line in cleaned.splitlines() if not line.lstrip().startswith("#")]
        cleaned = "\n".join(kept).strip()
    if redactor is not None:
        cleaned = redactor(cleaned)
    return cleaned


def _sanitize_value(
    value: Any,
    *,
    redactor: TextRedactor | None,
    strip_comments: bool,
    max_list_items: int | None,
    truncation_policy: str,
) -> Any:
    """Deep-copy and apply pure list bounding and text sanitization to one field value."""
    copied = deepcopy(value)
    if isinstance(copied, str):
        return _clean_text(copied, redactor=redactor, strip_comments=strip_comments)
    if isinstance(copied, list):
        bounded = copied
        if max_list_items is not None and len(bounded) > max_list_items:
            bounded = (
                bounded[-max_list_items:]
                if truncation_policy == "drop_oldest"
                else bounded[:max_list_items]
            )
        return [
            _sanitize_value(
                item,
                redactor=redactor,
                strip_comments=strip_comments,
                max_list_items=None,
                truncation_policy=truncation_policy,
            )
            for item in bounded
        ]
    if isinstance(copied, dict):
        return {
            key: _sanitize_value(
                val,
                redactor=redactor,
                strip_comments=strip_comments,
                max_list_items=None,
                truncation_policy=truncation_policy,
            )
            for key, val in copied.items()
        }
    return copied


def _project_retry_context(
    retry_context: Mapping[str, Any],
    *,
    redactor: TextRedactor | None,
) -> dict[str, Any]:
    """Return a deep-copied, whitelisted, redacted retry-context mapping."""
    projected: dict[str, Any] = {}
    for field in RETRY_CONTEXT_FIELDS:
        if field in retry_context:
            projected[field] = _sanitize_value(
                retry_context[field],
                redactor=redactor,
                strip_comments=False,
                max_list_items=None,
                truncation_policy="prioritize_errors",
            )
    return projected


def _project_skills(
    skill_names: Sequence[str],
    skill_loader: SkillLoader | None,
    redactor: TextRedactor | None,
) -> list[str]:
    """Resolve and sanitize normalized skill summaries for projection."""
    normalized = list(dict.fromkeys(name.strip() for name in skill_names if name.strip()))
    if not normalized:
        return []
    loaded = [skill_loader(name) if skill_loader is not None else name for name in normalized]
    return [_clean_text(str(item), redactor=redactor, strip_comments=False) for item in loaded]


def _build_ledger_slice(
    state: Mapping[str, Any],
    effective_fields: Sequence[str],
    config: Mapping[str, Any],
    active_redactor: TextRedactor | None,
) -> dict[str, Any]:
    """Extract and sanitize whitelisted Ledger fields according to ``config``."""
    ledger_slice: dict[str, Any] = {}
    for field in effective_fields:
        if field in state:
            ledger_slice[field] = _sanitize_value(
                state[field],
                redactor=active_redactor,
                strip_comments=bool(config["strip_comments"]),
                max_list_items=config["max_list_items"],
                truncation_policy=str(config["truncation_policy"]),
            )
    if "phase" in effective_fields and "phase" not in ledger_slice:
        ledger_slice["phase"] = "unknown"
    return ledger_slice


def project_ledger_slice(  # noqa: PLR0913
    state: Mapping[str, Any],
    step_name: str,
    *,
    include_fields: Sequence[str] = ("phase",),
    skill_names: Sequence[str] = (),
    skill_loader: SkillLoader | None = None,
    input_format: Mapping[str, Any] | None = None,
    retry_context: Mapping[str, Any] | None = None,
    redactor: TextRedactor | None = None,
) -> dict[str, Any]:
    """Return a fresh minimal projection payload from the Ledger state.

    Keeps only whitelisted Ledger fields requested via ``input_format`` or
    ``include_fields``, optionally hydrates whitelisted ``retry_context``, and
    deep-copies values so downstream consumers leave the source state intact.
    """
    config = resolve_slice_config(input_format, fallback_fields=include_fields)
    active_redactor = redactor if config["redact_secrets"] else None
    projected: dict[str, Any] = {
        "step": step_name,
        "ledger_slice": _build_ledger_slice(
            state,
            config["allowed_ledger_fields"],
            config,
            active_redactor,
        ),
    }
    if config["format_id"] is not None:
        projected["input_format_id"] = config["format_id"]
    if isinstance(input_format, Mapping):
        projected["projection_config"] = {
            "serialization": config["serialization"],
            "max_context_tokens": config["max_context_tokens"],
            "truncation_policy": config["truncation_policy"],
        }

    skills = _project_skills(skill_names, skill_loader, active_redactor)
    if skills:
        projected["skills"] = skills

    if isinstance(retry_context, Mapping) and retry_context and config["include_retry_context"]:
        projected_retry = _project_retry_context(retry_context, redactor=active_redactor)
        if projected_retry:
            projected["retry_context"] = projected_retry

    return projected


def _format_retry_fragment(retry_context: Any, *, markdown: bool) -> str:
    """Format an optional retry_context block for inline or markdown prompts."""
    if not isinstance(retry_context, Mapping) or not retry_context:
        return ""
    attempt = retry_context.get("attempt")
    error = retry_context.get("previous_error", "")
    failure_ids = retry_context.get("failure_ids", [])
    if markdown:
        lines = ["## Retry Context"]
        if attempt is not None:
            lines.append(f"- Attempt: {attempt}")
        if failure_ids:
            lines.append(f"- Failure IDs: {failure_ids}")
        if error:
            lines.append(f"- Previous Error: {error}")
        return "\n".join(lines)
    pieces = [f"attempt={attempt}"] if attempt is not None else []
    if failure_ids:
        pieces.append(f"failures={failure_ids}")
    if error:
        pieces.append(f"error={error}")
    return f"Retry: {', '.join(pieces)}." if pieces else ""


def _truncate_prompt(
    prompt: str,
    max_tokens: int | None,
    truncation_policy: str,
    *,
    priority_suffix: str = "",
) -> str:
    """Enforce deterministic token budget truncation on a rendered prompt."""
    if max_tokens is None or estimate_token_count(prompt) <= max_tokens:
        return prompt
    max_chars = max(16, max_tokens * CHARS_PER_TOKEN_ESTIMATE)
    if truncation_policy == "prioritize_errors" and priority_suffix:
        suffix = priority_suffix.strip()
        if len(suffix) >= max_chars:
            return f"{suffix[: max_chars - 3]}..."
        separator = "\n" if "\n" in prompt else " "
        prefix_budget = max_chars - len(suffix) - len(separator)
        if prefix_budget <= MIN_TRUNCATED_PREFIX_CHARS:
            return suffix[:max_chars]
        prefix = f"{prompt[: prefix_budget - 3].rstrip()}..."
        return f"{prefix}{separator}{suffix}"
    return f"{prompt[: max_chars - 3].rstrip()}..."


def _render_markdown_prompt(
    step: str,
    phase: str,
    ledger_slice: Mapping[str, Any],
    skills: Sequence[Any],
    retry_fragment: str,
) -> str:
    """Render projected slice sections as structured markdown for audit profiles."""
    sections = [f"## Step\n{step}", f"## Ledger Slice\n- phase: {phase}"]
    for field in LEDGER_SLICE_FIELDS:
        if field == "phase" or field not in ledger_slice:
            continue
        sections.append(f"- {field}: {ledger_slice[field]}")
    if skills:
        joined = "\n".join(f"- {item}" for item in skills)
        sections.append(f"## Skills\n{joined}")
    if retry_fragment:
        sections.append(retry_fragment)
    return "\n\n".join(sections)


def render_projected_prompt(
    projected: Mapping[str, Any],
    *,
    input_format: Mapping[str, Any] | None = None,
) -> str:
    """Render a projected slice dictionary into a compact deterministic prompt."""
    effective_format: Mapping[str, Any] | None = input_format
    if effective_format is None and isinstance(projected.get("projection_config"), Mapping):
        effective_format = projected["projection_config"]
    config = resolve_slice_config(effective_format)
    step = str(projected.get("step", "unknown"))
    raw_slice = projected.get("ledger_slice", {})
    ledger_slice: Mapping[str, Any] = raw_slice if isinstance(raw_slice, Mapping) else {}
    phase = str(ledger_slice.get("phase", "unknown"))

    raw_skills = projected.get("skills")
    skills: Sequence[Any] = (
        raw_skills
        if isinstance(raw_skills, Sequence) and not isinstance(raw_skills, str | bytes)
        else ()
    )
    is_markdown = config["serialization"] == "markdown_structured"
    retry_fragment = _format_retry_fragment(projected.get("retry_context"), markdown=is_markdown)

    if is_markdown:
        rendered = _render_markdown_prompt(step, phase, ledger_slice, skills, retry_fragment)
    else:
        parts = [f"Step: {step}. Phase: {phase}."]
        for field in LEDGER_SLICE_FIELDS:
            if field == "phase" or field not in ledger_slice:
                continue
            parts.append(f"{field}: {ledger_slice[field]}.")
        if skills:
            joined = "; ".join(str(item) for item in skills)
            parts.append(f"Skills: {joined}.")
        if retry_fragment:
            parts.append(retry_fragment)
        rendered = " ".join(parts)

    return _truncate_prompt(
        rendered,
        config["max_context_tokens"],
        str(config["truncation_policy"]),
        priority_suffix=retry_fragment,
    )


def project_context(  # noqa: PLR0913
    state: Mapping[str, Any],
    step_name: str,
    *,
    include_fields: Sequence[str] = ("phase",),
    skill_names: Sequence[str] = (),
    skill_loader: SkillLoader | None = None,
    input_format: Mapping[str, Any] | None = None,
    retry_context: Mapping[str, Any] | None = None,
    redactor: TextRedactor | None = None,
) -> str:
    """Project a minimal prompt string directly from Ledger state and step name."""
    projected = project_ledger_slice(
        state,
        step_name,
        include_fields=include_fields,
        skill_names=skill_names,
        skill_loader=skill_loader,
        input_format=input_format,
        retry_context=retry_context,
        redactor=redactor,
    )
    return render_projected_prompt(projected, input_format=input_format)
