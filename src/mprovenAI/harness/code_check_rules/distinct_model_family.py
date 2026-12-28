"""Pure-stdlib deterministic model-family normalization and Drafter/Checker diversity gate."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

DEFAULT_FAMILY_POLICY_PATH = Path("catalogs/eval_benchmarks.json")

_DEFAULT_HOST_TIER_SUFFIXES: tuple[str, ...] = (
    "latest",
    "free",
    "exacto",
    "nitro",
    "floor",
    "online",
    "beta",
    "preview",
    "exp",
    "extended",
    "thinking",
    "cloud",
)
_DEFAULT_TUNING_SUFFIXES: tuple[str, ...] = (
    "instruct",
    "it",
    "chat",
    "base",
    "hf",
    "qat",
    "turbo",
    "fp8",
    "fp16",
    "bf16",
    "int4",
    "int8",
    "awq",
    "gptq",
    "gguf",
    "ggml",
)
_DEFAULT_QUANT_PATTERNS: tuple[str, ...] = (
    r"^i?q[0-9]+(?:_[a-z0-9]+)*$",
    r"^f(?:p)?(?:4|8|16|32)$",
    r"^bf16$",
)
_DEFAULT_DATE_PATTERNS: tuple[str, ...] = (
    r"^(?:19|20)[0-9]{6}$",
    r"^(?:0[1-9]|1[0-2])-(?:19|20)[0-9]{2}$",
    r"^(?:19|20)[0-9]{2}-(?:0[1-9]|1[0-2])(?:-[0-3][0-9])?$",
    r"^(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])$",
)
_DEFAULT_FAMILY_SIZE_PATTERNS: tuple[str, ...] = (
    r"^a?[0-9]+(?:\.[0-9]+)?[bmkt]$",
    r"^[0-9]+x[0-9]+(?:\.[0-9]+)?[bm]$",
    r"^e[0-9]+(?:\.[0-9]+)?[bm]$",
)
_DEFAULT_FAMILY_VERSION_PATTERNS: tuple[str, ...] = (r"^v?[0-9]+(?:\.[0-9]+)*$",)
_DEFAULT_FAMILY_VARIANT_SUFFIXES: tuple[str, ...] = (
    "flash",
    "lite",
    "mini",
    "nano",
    "micro",
    "tiny",
    "small",
    "medium",
    "large",
    "pro",
    "ultra",
    "max",
    "plus",
    "super",
    "preview",
    "vision",
    "vl",
    "turbo",
    "air",
    "expanse",
    "versatile",
    "instant",
    "fast",
    "lightning",
    "reasoning",
    "coder",
    "code",
    "math",
    "distill",
    "omni",
    "sonnet",
    "haiku",
    "opus",
    "spark",
    "experimental",
)
_LETTER_DIGIT_RE = re.compile(r"([a-z])([0-9])")
_REQUIRED_WIRING_TARGETS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("adapters/model_check_parts/gate_loop.py", ("allow_same_family", "distinct_model_family")),
    (
        "adapters/model_check_parts/reviewer_diversity.py",
        ("canonical_model_family", "allow_same_family"),
    ),
    ("adapters/model_check_parts/feedback_routing.py", ("allow_same_family",)),
    (
        "adapters/pipeline_parts/routing.py",
        ("distinct_model_family_check", "canonical_model_family"),
    ),
)


def _compile_all(patterns: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pat, re.IGNORECASE) for pat in patterns)


@dataclass(frozen=True)
class ModelFamilyPolicy:
    """Declarative model-family normalization rules loaded from ``eval_benchmarks.json``."""

    namespace_separator: str = "/"
    host_tier_suffixes: frozenset[str] = frozenset(_DEFAULT_HOST_TIER_SUFFIXES)
    tuning_suffix_tokens: frozenset[str] = frozenset(_DEFAULT_TUNING_SUFFIXES)
    quantization_patterns: tuple[re.Pattern[str], ...] = _compile_all(_DEFAULT_QUANT_PATTERNS)
    date_suffix_patterns: tuple[re.Pattern[str], ...] = _compile_all(_DEFAULT_DATE_PATTERNS)
    family_size_patterns: tuple[re.Pattern[str], ...] = _compile_all(_DEFAULT_FAMILY_SIZE_PATTERNS)
    family_version_patterns: tuple[re.Pattern[str], ...] = _compile_all(
        _DEFAULT_FAMILY_VERSION_PATTERNS
    )
    family_variant_suffix_tokens: frozenset[str] = frozenset(_DEFAULT_FAMILY_VARIANT_SUFFIXES)


def _str_tuple(raw: Any, fallback: Sequence[str]) -> tuple[str, ...]:
    if isinstance(raw, list) and raw:
        cleaned = tuple(str(item).strip().lower() for item in raw if str(item).strip())
        if cleaned:
            return cleaned
    return tuple(fallback)


def _compile_patterns(raw: Any, fallback: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    compiled: list[re.Pattern[str]] = []
    for pat in _str_tuple(raw, fallback):
        try:
            compiled.append(re.compile(pat, re.IGNORECASE))
        except re.error:
            continue
    return tuple(compiled) or tuple(re.compile(p, re.IGNORECASE) for p in fallback)


def load_model_family_policy(
    path: Path = DEFAULT_FAMILY_POLICY_PATH,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> ModelFamilyPolicy:
    """Load declarative family normalization rules from ``model_lineage_policy``."""
    doc = catalog
    if doc is None:
        loaded, err = load_catalog_payload(path)
        doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    raw = doc.get("model_lineage_policy") if isinstance(doc, Mapping) else None
    if not isinstance(raw, Mapping):
        return ModelFamilyPolicy()
    sep = str(raw.get("namespace_separator") or "/").strip() or "/"
    return ModelFamilyPolicy(
        namespace_separator=sep,
        host_tier_suffixes=frozenset(
            _str_tuple(raw.get("host_tier_suffixes"), _DEFAULT_HOST_TIER_SUFFIXES)
        ),
        tuning_suffix_tokens=frozenset(
            _str_tuple(raw.get("tuning_suffix_tokens"), _DEFAULT_TUNING_SUFFIXES)
        ),
        quantization_patterns=_compile_patterns(
            raw.get("quantization_patterns"), _DEFAULT_QUANT_PATTERNS
        ),
        date_suffix_patterns=_compile_patterns(
            raw.get("date_suffix_patterns"), _DEFAULT_DATE_PATTERNS
        ),
        family_size_patterns=_compile_patterns(
            raw.get("family_size_patterns"), _DEFAULT_FAMILY_SIZE_PATTERNS
        ),
        family_version_patterns=_compile_patterns(
            raw.get("family_version_patterns"), _DEFAULT_FAMILY_VERSION_PATTERNS
        ),
        family_variant_suffix_tokens=frozenset(
            _str_tuple(raw.get("family_variant_suffix_tokens"), _DEFAULT_FAMILY_VARIANT_SUFFIXES)
        ),
    )


def _strip_trailing_date(text: str, patterns: Sequence[re.Pattern[str]]) -> str:
    cleaned = text.strip("-")
    for pat in patterns:
        raw_pat = pat.pattern.lstrip("^").rstrip("$")
        cleaned = re.sub(rf"[-_:](?:{raw_pat})$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip("-_:")


def _is_family_noise_token(token: str, pol: Any) -> bool:
    if (
        token in pol.host_tier_suffixes
        or token in pol.tuning_suffix_tokens
        or token in pol.family_variant_suffix_tokens
    ):
        return True
    groups = (
        pol.quantization_patterns,
        pol.date_suffix_patterns,
        pol.family_size_patterns,
        pol.family_version_patterns,
    )
    return any(pat.fullmatch(token) for group in groups for pat in group)


def _expand_family_tokens(raw_tokens: Sequence[str], pol: Any) -> list[str]:
    expanded: list[str] = []
    for tok in raw_tokens:
        if _is_family_noise_token(tok, pol):
            continue
        split_tok = _LETTER_DIGIT_RE.sub(r"\1-\2", tok.replace("_", "-"))
        expanded.extend(part for part in split_tok.split("-") if part)
    return expanded


def canonical_model_family(
    upstream_model: str | None,
    *,
    explicit_family: str | None = None,
    policy: Any | None = None,
) -> str:
    """Normalize an upstream model ID into its canonical model family stem."""
    pol = policy or load_model_family_policy()
    raw = (explicit_family or upstream_model or "").strip()
    if not raw:
        return ""
    if pol.namespace_separator in raw:
        raw = raw.rsplit(pol.namespace_separator, 1)[-1].strip()
    lowered = _strip_trailing_date(raw.lower(), pol.date_suffix_patterns)
    raw_tokens = [tok for tok in re.split(r"[:\-\s]+", lowered) if tok]
    if not raw_tokens:
        return ""
    parts = _expand_family_tokens(raw_tokens, pol)
    if not parts:
        return raw_tokens[0]
    kept = [parts[0]]
    for part in parts[1:]:
        if not _is_family_noise_token(part, pol):
            kept.append(part)
    return "-".join(kept)


def is_same_model_family(
    left_upstream: str | None,
    right_upstream: str | None,
    *,
    policy: Any | None = None,
) -> bool:
    """Return True when two model IDs resolve to the same non-empty canonical family."""
    pol = policy or load_model_family_policy()
    left = canonical_model_family(left_upstream, policy=pol)
    right = canonical_model_family(right_upstream, policy=pol)
    return bool(left and right and left == right)


def _pair_field(payload: Mapping[str, Any], role: str, keys: Sequence[str]) -> str:
    nested = payload.get(role)
    if isinstance(nested, Mapping):
        for key in keys:
            val = str(nested.get(key) or "").strip()
            if val:
                return val
    for key in keys:
        val = str(payload.get(f"{role}_{key}") or "").strip()
        if val:
            return val
    return ""


def distinct_model_family_check(
    payload: Mapping[str, Any],
    *,
    policy: Any | None = None,
) -> list[str]:
    """Return blocking findings when Drafter and Checker share a provider or model family."""
    if not isinstance(payload, Mapping):
        return ["distinct_model_family_gate: pair payload must be a mapping"]
    if bool(payload.get("allow_same_family")):
        return []
    pol = policy or load_model_family_policy()
    d_prov = _pair_field(payload, "drafter", ("canonical_provider", "provider")).lower()
    c_prov = _pair_field(payload, "checker", ("canonical_provider", "provider")).lower()
    d_model = _pair_field(payload, "drafter", ("upstream_model", "model", "model_id"))
    c_model = _pair_field(payload, "checker", ("upstream_model", "model", "model_id"))

    findings: list[str] = []
    if d_prov and c_prov and d_prov == c_prov:
        findings.append(
            f"same_provider: drafter and checker share canonical provider {d_prov!r}; "
            "pair distinct providers or pass --allow-same-family"
        )
    d_fam = canonical_model_family(d_model or None, policy=pol)
    c_fam = canonical_model_family(c_model or None, policy=pol)
    if d_fam and c_fam and d_fam == c_fam:
        findings.append(
            f"same_model_family: drafter ({d_model}) and checker ({c_model}) share canonical "
            f"model family {d_fam!r}; pair distinct families or pass --allow-same-family"
        )
    return findings


def distinct_model_family_wiring_check(base_dir: Path = Path(".")) -> list[str]:
    """Verify catalog policy rules and runtime enforcement wiring stay intact."""
    root, findings = Path(base_dir), []
    doc, err = load_catalog_payload(root / DEFAULT_FAMILY_POLICY_PATH)
    raw = doc.get("model_lineage_policy") if err is None and isinstance(doc, Mapping) else None
    if not isinstance(raw, Mapping):
        findings.append(
            f"distinct_model_family_gate: missing policy in {DEFAULT_FAMILY_POLICY_PATH}"
        )
    else:
        for key in (
            "family_size_patterns",
            "family_version_patterns",
            "family_variant_suffix_tokens",
        ):
            if not isinstance(raw.get(key), list) or not raw.get(key):
                findings.append(
                    f"distinct_model_family_gate: model_lineage_policy.{key} must be non-empty"
                )
    for rel_path, tokens in _REQUIRED_WIRING_TARGETS:
        target = root / rel_path
        if not target.is_file():
            findings.append(f"distinct_model_family_gate: missing runtime module {rel_path}")
            continue
        text = target.read_text(encoding="utf-8")
        findings.extend(
            f"distinct_model_family_gate: {rel_path} missing required wiring {token!r}"
            for token in tokens
            if token not in text
        )
    return findings


__all__ = [
    "DEFAULT_FAMILY_POLICY_PATH",
    "ModelFamilyPolicy",
    "canonical_model_family",
    "distinct_model_family_check",
    "distinct_model_family_wiring_check",
    "is_same_model_family",
    "load_model_family_policy",
]
