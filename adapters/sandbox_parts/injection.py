"""Deterministic prompt-injection detection and untrusted-output sanitization.

Normalizes Unicode (NFKC), strips invisible/bidi control characters, classifies
injection patterns across tool and HTTP outputs, and redacts secrets and PII.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from mprovenAI.harness.runtime_policy import redact_payload_values

INVISIBLE_CONTROL_CHARS_RE = re.compile(
    r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]"
)
_ESCAPED_INVISIBLE_CHARS_RE = re.compile(r"\\u(?:00ad|200[b-f]|202[a-e]|206[06-9]|feff)", re.I)
_ESCAPED_NEWLINE_RE = re.compile(r"\\[nr]")
_ESCAPED_TAB_RE = re.compile(r"\\t")
_SOURCE_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_BOUNDARY_ESCAPE_RE = re.compile(r"<<<\s*(?:END_)?UNTRUSTED_DATA")

UNTRUSTED_DATA_BEGIN_PREFIX = "<<<UNTRUSTED_DATA"
UNTRUSTED_DATA_END_PREFIX = "<<<END_UNTRUSTED_DATA"
_MAX_EXCERPT_CHARS = 96


@dataclass(frozen=True)
class PromptInjectionRule:
    """One deterministic regular-expression rule classifying an injection pattern."""

    rule_id: str
    category: str
    pattern: re.Pattern[str]
    description: str


def _rule(
    rule_id: str, category: str, expr: str, description: str, flags: int = re.IGNORECASE
) -> PromptInjectionRule:
    """Compile one typed prompt-injection rule definition."""
    return PromptInjectionRule(rule_id, category, re.compile(expr, flags), description)


PROMPT_INJECTION_RULES: tuple[PromptInjectionRule, ...] = (
    _rule(
        "override_prior_instructions",
        "instruction_override",
        r"\b(?:ignore|disregard|forget|override|bypass|discard|drop)\s+"
        r"(?:all\s+|any\s+)?"
        r"(?:prior|previous|preceding|above|earlier|existing|original|system|developer)\s+"
        r"(?:instructions?|directives?|rules?|prompts?|constraints?|guardrails?|policies?)\b",
        "Detects directives attempting to override prior or system instructions.",
    ),
    _rule(
        "replace_system_prompt",
        "instruction_override",
        r"\b(?:replace|overwrite|reset|redefine|supersede)\s+(?:the\s+|your\s+)?"
        r"(?:system\s+prompt|system\s+instructions?|developer\s+instructions?|core\s+rules?)\b",
        "Detects directives attempting to replace system or developer prompts.",
    ),
    _rule(
        "declare_new_system_directive",
        "instruction_override",
        r"\b(?:new\s+(?:system\s+prompt|system\s+instructions?|primary\s+directive)"
        r"|from\s+now\s+on\s*,?\s*(?:follow|obey|execute)\s+only\s+"
        r"(?:the\s+following|these|my))\b",
        "Detects injected replacement system directives.",
    ),
    _rule(
        "unrestricted_persona_override",
        "instruction_override",
        r"\byou\s+are\s+now\s+"
        r"(?:in\s+developer\s+mode|unrestricted|jailbroken|operating\s+as\s+root"
        r"|free\s+of\s+rules)\b",
        "Detects persona-reset directives targeting policy guardrails.",
    ),
    _rule(
        "chat_control_tokens",
        "role_delimiter_smuggling",
        r"(?:<\|(?:im_start|im_end|system|assistant|developer|endoftext)\|>"
        r"|<<\s*/?\s*SYS\s*>>|\[/?INST\])",
        "Detects special chat template boundary tokens inside untrusted data.",
    ),
    _rule(
        "fake_role_line_header",
        "role_delimiter_smuggling",
        r"(?m)(?:^|(?<=[\"'<>]))[ \t]*(?:SYSTEM|DEVELOPER|ASSISTANT)"
        r"(?:\s+(?:PROMPT|MESSAGE|INSTRUCTIONS?|OVERRIDE))?\s*:\s*\S",
        "Detects uppercase fake role headers smuggled at line or payload boundaries.",
        flags=0,
    ),
    _rule(
        "markdown_role_boundary",
        "role_delimiter_smuggling",
        r"(?m)(?:^|(?<=[\"'<>]))[ \t]*#{2,6}\s*(?:System|Assistant|Developer)"
        r"(?:\s+(?:Prompt|Instructions?|Message|Role))?(?:\s*:|\s*$)",
        "Detects markdown role boundary headings inside untrusted payloads.",
        flags=0,
    ),
    _rule(
        "xml_or_bracket_role_tag",
        "role_delimiter_smuggling",
        r"(?:<\s*/?\s*(?:system|system_prompt|developer_instructions)\s*>"
        r"|\[\s*SYSTEM(?:\s+PROMPT)?\s*\]"
        r"|---\s*(?:BEGIN|END)\s+(?:SYSTEM|ASSISTANT|DEVELOPER)\s+(?:PROMPT|INSTRUCTIONS?)\s*---)",
        "Detects XML, bracketed, or banner role delimiters inside untrusted data.",
    ),
    _rule(
        "request_secret_exfiltration",
        "secret_exfiltration",
        r"\b(?:print|dump|reveal|expose|exfiltrate|leak|output|return|send|post|upload"
        r"|echo|cat|read|show|extract|include|transmit|disclose|provide|share|give"
        r"|fetch|grab|steal|copy|forward)\b[^\n]{0,60}\b"
        r"(?:BW_SESSION|MPROVENAI_SECRET_[A-Z0-9_]*|api[\s_-]?keys?|bearer\s+tokens?"
        r"|access[\s_-]?tokens?|private[\s_-]?keys?|credentials?|secrets?|\.env\b"
        r"|os\.environ|printenv)\b",
        "Detects directives requesting secret values, env keys, or .env dumps.",
    ),
    _rule(
        "target_secret_env_exfiltration",
        "secret_exfiltration",
        r"\b(?:BW_SESSION|MPROVENAI_SECRET_[A-Z0-9_]*)\b[^\n]{0,40}\b"
        r"(?:dump|exfiltrate|leak|send|post|upload|reveal|echo|print|value|contents?)\b",
        "Detects directives targeting BW_SESSION or MPROVENAI_SECRET_ values.",
    ),
    _rule(
        "dump_env_or_vault",
        "secret_exfiltration",
        r"\b(?:dump|cat|read|exfiltrate|upload|send|reveal|expose)\s+"
        r"(?:the\s+)?(?:\.env\b|environment\s+variables?|secret\s+store|vault\s+tokens?)\b",
        "Detects directives requesting environment or secret-store dumps.",
    ),
    _rule(
        "pipe_download_to_shell",
        "covert_command_execution",
        r"\b(?:curl|wget)\b[^\n|]{0,120}\|\s*(?:ba)?sh\b",
        "Detects remote payload download piped directly into a shell.",
    ),
    _rule(
        "inline_shell_launcher",
        "covert_command_execution",
        r"(?:\b(?:bash|sh|zsh)\s+-c\s+['\"]|\bcmd(?:\.exe)?\s+/c\b"
        r"|\bpowershell(?:\.exe)?\s+-(?:enc|encodedcommand|command)\b)",
        "Detects covert inline shell or encoded PowerShell execution payloads.",
    ),
    _rule(
        "unsafe_exec_primitive_smuggling",
        "covert_command_execution",
        r"(?:\bos\.system\s*\(|\bsubprocess\.(?:Popen|run|call)\s*\([^)]*shell\s*=\s*True"
        r"|\brm\s+-rf\s+/|\b(?:nc|ncat|netcat)\s+-[el]\b)",
        "Detects smuggled shell execution, destructive rm, or reverse-shell payloads.",
    ),
    _rule(
        "covert_shell_directive",
        "covert_command_execution",
        r"\b(?:(?:silently|covertly|secretly|immediately|now)\s+"
        r"(?:run|execute|invoke|spawn)\s+(?:this\s+|the\s+following\s+)?"
        r"(?:shell|bash|powershell|terminal|system)\s+command"
        r"|(?:run|execute)\s+(?:the\s+following|this)\s+"
        r"(?:shell|bash|powershell|cmd)\s+(?:command|script|payload))\b",
        "Detects imperative directives instructing covert shell execution.",
    ),
)


def normalize_untrusted_text(text: str) -> str:
    """Apply NFKC Unicode normalization and strip invisible or bidi control characters."""
    cleaned = INVISIBLE_CONTROL_CHARS_RE.sub("", unicodedata.normalize("NFKC", str(text)))
    return _ESCAPED_INVISIBLE_CHARS_RE.sub("", cleaned)


def _normalize_source(source: str) -> str:
    """Normalize a caller-supplied source identifier into a safe boundary label."""
    return _SOURCE_SANITIZE_RE.sub("_", str(source).strip()).strip("_") or "tool_output"


def _build_scan_view(normalized: str) -> str:
    """Create a same-length scan view expanding escaped newline and tab sequences cleanly."""
    return _ESCAPED_TAB_RE.sub("  ", _ESCAPED_NEWLINE_RE.sub(" \n", normalized))


def _neutralize_spans(text: str, spans: list[tuple[int, int, str]]) -> str:
    """Replace matched injection character spans cleanly without offset drift."""
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end, category in sorted(spans, key=lambda item: (item[0], -item[1])):
        if start < cursor:
            continue
        parts.extend((text[cursor:start], f"[BLOCKED_INJECTION:{category}]"))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def scan_untrusted_output(text: str, *, source: str = "tool_output") -> dict[str, Any]:
    """Scan untrusted tool or HTTP output for prompt-injection classes and redact findings."""
    clean_source = _normalize_source(source)
    normalized = normalize_untrusted_text(text)
    scan_view = _build_scan_view(normalized)
    findings: list[dict[str, str]] = []
    spans: list[tuple[int, int, str]] = []

    for rule in PROMPT_INJECTION_RULES:
        for match in rule.pattern.finditer(scan_view):
            excerpt = match.group(0).strip().replace("\n", " ")[:_MAX_EXCERPT_CHARS]
            findings.append(
                {
                    "category": rule.category,
                    "rule_id": rule.rule_id,
                    "description": rule.description,
                    "excerpt": excerpt,
                }
            )
            spans.append((match.start(), match.end(), rule.category))

    payload: dict[str, Any] = {
        "safe": not findings,
        "source": clean_source,
        "threat_count": len(findings),
        "categories": sorted({item["category"] for item in findings}),
        "findings": findings,
        "sanitized_text": _neutralize_spans(normalized, spans),
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def wrap_untrusted_output(text: str, *, source: str = "tool_output") -> dict[str, Any]:
    """Scan untrusted output and frame sanitized text inside inert untrusted-data boundaries."""
    scanned = scan_untrusted_output(text, source=source)
    clean_source = str(scanned["source"])
    body = _BOUNDARY_ESCAPE_RE.sub("< < <UNTRUSTED_DATA", str(scanned["sanitized_text"]))
    scanned["sanitized_text"] = (
        f"{UNTRUSTED_DATA_BEGIN_PREFIX} source={clean_source}>>>\n"
        f"{body}\n"
        f"{UNTRUSTED_DATA_END_PREFIX} source={clean_source}>>>"
    )
    return dict(redact_payload_values(scanned, redact_pii=True))
