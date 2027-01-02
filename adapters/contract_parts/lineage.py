"""Layer 0 pure loopback, local-tag, provider-key, and canonical model-lineage helpers."""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib import parse as urllib_parse
from urllib.parse import urlparse

from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_check_rules.distinct_model_family import (
    _DEFAULT_DATE_PATTERNS,
    _DEFAULT_FAMILY_SIZE_PATTERNS,
    _DEFAULT_FAMILY_VARIANT_SUFFIXES,
    _DEFAULT_FAMILY_VERSION_PATTERNS,
    _DEFAULT_HOST_TIER_SUFFIXES,
    _DEFAULT_QUANT_PATTERNS,
    _DEFAULT_TUNING_SUFFIXES,
    distinct_model_family_check,
)
from mprovenAI.harness.code_check_rules.distinct_model_family import (
    canonical_model_family as _core_canonical_model_family,
)
from mprovenAI.harness.code_check_rules.distinct_model_family import (
    is_same_model_family as _core_is_same_model_family,
)

DEFAULT_LINEAGE_POLICY_PATH = Path("catalogs/eval_benchmarks.json")
_REPO_ROOT = Path(__file__).resolve().parents[2]

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
_LATEST_SUFFIX = ":latest"
_DEFAULT_LOCAL_PREFIXES: tuple[str, ...] = ("local", "workstation")
_LOCAL_RUNTIME_PROVIDERS: frozenset[str] = frozenset(
    {"local", "local_gpu", "local_cpu", "ollama", "vllm", "llama_cpp", "lm_studio"}
)
_LETTER_DIGIT_RE = re.compile(r"([a-z])([0-9])")
_LINEAGE_POLICY_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], ModelLineagePolicy]] = {}
_ROSTER_HYGIENE_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], dict[str, Any]]] = {}


def endpoint_host(endpoint_url: str | None) -> str:
    """Return the lowercase hostname of ``endpoint_url`` or a neutral placeholder."""
    host = (urlparse(endpoint_url or "").hostname or "").strip().lower()
    return host or "unspecified-host"


def is_loopback_endpoint(endpoint_url: str | None) -> bool:
    """Return True when ``endpoint_url`` targets a loopback inference runtime."""
    return endpoint_host(endpoint_url) in _LOOPBACK_HOSTS


def _candidate_local_tags(req: str) -> list[str]:
    if ":" not in req:
        return [req, f"{req}{_LATEST_SUFFIX}"]
    if req.lower().endswith(_LATEST_SUFFIX):
        return [req, req[: -len(_LATEST_SUFFIX)]]
    return [req]


def _normalize_discovered_tags(discovered_models: Sequence[str] | None) -> list[str]:
    if not discovered_models:
        return []
    return [clean for item in discovered_models if (clean := str(item).strip())]


def _match_candidates(candidates: Sequence[str], tags: Sequence[str]) -> str | None:
    for cand in candidates:
        if cand in tags:
            return cand
    lower_map = {tag.lower(): tag for tag in tags}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def match_local_model_tag(
    requested: str | None,
    discovered_models: Sequence[str] | None,
) -> str | None:
    """Resolve ``requested`` against ``discovered_models``, handling ``:latest`` tag differences."""
    req = requested.strip() if isinstance(requested, str) else ""
    tags = _normalize_discovered_tags(discovered_models)
    if not req or not tags:
        return None
    return _match_candidates(_candidate_local_tags(req), tags)


def is_model_loaded_in_vram(
    model_tag: str | None,
    loaded_models: Collection[str] | None,
) -> bool | None:
    """Return True when ``model_tag`` is resident in VRAM, False when cold, None if unknown."""
    if loaded_models is None:
        return None
    clean_tag = str(model_tag or "").strip()
    if not clean_tag:
        return None
    candidates = [str(m).strip() for m in loaded_models if str(m).strip()]
    return match_local_model_tag(clean_tag, candidates) is not None


def canonical_local_endpoint(raw: Any) -> str:
    """Normalize local loopback endpoints so ``localhost``, ``127.0.0.1``, and ``0.0.0.0`` match."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw.strip()
    parsed = urllib_parse.urlsplit(text if "://" in text else f"http://{text}")
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    raw_host = parsed.hostname.lower()
    host = "localhost" if raw_host in {"127.0.0.1", "0.0.0.0", "::", "::1"} else raw_host
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urllib_parse.urlunsplit((parsed.scheme.lower(), netloc, parsed.path.rstrip("/"), "", ""))


def shares_local_loopback_host(endpoint_a: str | None, endpoint_b: str | None) -> bool:
    """Return True when both endpoints target the same local loopback host and port."""
    if not endpoint_a or not endpoint_b:
        return False
    if not (is_loopback_endpoint(endpoint_a) and is_loopback_endpoint(endpoint_b)):
        return False
    pa = urllib_parse.urlsplit(canonical_local_endpoint(endpoint_a))
    pb = urllib_parse.urlsplit(canonical_local_endpoint(endpoint_b))
    return bool(pa.netloc and pa.netloc == pb.netloc)


def is_co_resident_in_vram(
    drafter_tag: str | None,
    checker_tag: str | None,
    loaded_models: Collection[str] | None,
    *,
    vram_entries: Any = None,
    vram_capacity_bytes: int | None = None,
) -> bool:
    """Return True when drafter and checker are both resident in VRAM without eviction."""
    if not loaded_models or not drafter_tag or not checker_tag:
        return False
    if not (
        is_model_loaded_in_vram(drafter_tag, loaded_models)
        and is_model_loaded_in_vram(checker_tag, loaded_models)
    ):
        return False
    if (
        vram_capacity_bytes is not None
        and vram_capacity_bytes > 0
        and isinstance(vram_entries, list | tuple)
    ):
        total = sum(
            int(e["size_vram"])
            for e in vram_entries
            if isinstance(e, Mapping)
            and isinstance(e.get("size_vram"), int)
            and (
                is_model_loaded_in_vram(drafter_tag, [str(e.get("name") or "")])
                or is_model_loaded_in_vram(checker_tag, [str(e.get("name") or "")])
            )
        )
        if total > vram_capacity_bytes:
            return False
    return True


def loaded_models_from_runtimes(runtimes: Any) -> set[str] | None:
    """Extract resident VRAM model tags collected across reachable local runtimes."""
    if not isinstance(runtimes, list | tuple):
        return None
    found: set[str] = set()
    any_probed = False
    for rt in runtimes:
        if not isinstance(rt, Mapping) or not rt.get("reachable"):
            continue
        raw_loaded = rt.get("loaded_models")
        if isinstance(raw_loaded, list | tuple | set | frozenset):
            any_probed = True
            found.update(str(m).strip() for m in raw_loaded if str(m).strip())
    return found if any_probed else None


def resolve_sharded_catalog_path(path: Path, *, repo_root: Path | None = None) -> Path:
    """Resolve relative single-file or sharded catalog paths before falling back to repo root."""
    if (
        path.is_file()
        or path.is_dir()
        or (path.suffix == ".json" and path.with_suffix("").is_dir())
        or path.is_absolute()
    ):
        return path
    return (repo_root or _REPO_ROOT) / path


def catalog_mtime_signature(path: Path) -> tuple[tuple[str, int, int], ...]:
    """Compute an mtime/size signature for a single-file or sharded JSON catalog path."""
    if path.is_file():
        try:
            st = os.stat(path)
            return ((path.name, st.st_mtime_ns, st.st_size),)
        except OSError:
            return ()
    shard_dir = path.with_suffix("") if path.suffix == ".json" else path
    if not shard_dir.is_dir():
        return ()
    try:
        with os.scandir(shard_dir) as it:
            entries = sorted(
                (e for e in it if e.name.endswith(".json") and e.is_file()),
                key=lambda e: e.name,
            )
            return tuple((e.name, (st := e.stat()).st_mtime_ns, st.st_size) for e in entries)
    except OSError:
        return ()


_catalog_mtime_signature = catalog_mtime_signature


def load_roster_hygiene_floors(path: Path = DEFAULT_LINEAGE_POLICY_PATH) -> dict[str, Any]:
    """Load declarative ``local_roster_hygiene_policy`` thresholds from ``eval_benchmarks.json``."""
    target = resolve_sharded_catalog_path(path)
    cache_key = os.path.abspath(target)
    sig = catalog_mtime_signature(target)
    cached = _ROSTER_HYGIENE_CACHE.get(cache_key)
    if cached is not None and cached[0] == sig:
        return dict(cached[1])
    loaded, err = load_catalog_payload(target)
    raw = (
        loaded.get("local_roster_hygiene_policy")
        if err is None and isinstance(loaded, Mapping)
        else None
    )
    if not isinstance(raw, Mapping):
        raise ValueError("missing declarative local_roster_hygiene_policy in catalogs")
    result = dict(raw)
    _ROSTER_HYGIENE_CACHE[cache_key] = (sig, result)
    return dict(result)


@dataclass(frozen=True)
class ModelLineagePolicy:
    """Declarative suffix, quantization, and host-prefix rules loaded from catalogs."""

    namespace_separator: str = "/"
    host_tier_suffixes: frozenset[str] = frozenset(_DEFAULT_HOST_TIER_SUFFIXES)
    tuning_suffix_tokens: frozenset[str] = frozenset(_DEFAULT_TUNING_SUFFIXES)
    quantization_patterns: tuple[re.Pattern[str], ...] = tuple(
        re.compile(pat, re.IGNORECASE) for pat in _DEFAULT_QUANT_PATTERNS
    )
    date_suffix_patterns: tuple[re.Pattern[str], ...] = tuple(
        re.compile(pat, re.IGNORECASE) for pat in _DEFAULT_DATE_PATTERNS
    )
    local_provider_prefixes: tuple[str, ...] = _DEFAULT_LOCAL_PREFIXES
    family_size_patterns: tuple[re.Pattern[str], ...] = tuple(
        re.compile(pat, re.IGNORECASE) for pat in _DEFAULT_FAMILY_SIZE_PATTERNS
    )
    family_version_patterns: tuple[re.Pattern[str], ...] = tuple(
        re.compile(pat, re.IGNORECASE) for pat in _DEFAULT_FAMILY_VERSION_PATTERNS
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


def load_model_lineage_policy(
    path: Path = DEFAULT_LINEAGE_POLICY_PATH,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> ModelLineagePolicy:
    """Load declarative ``model_lineage_policy`` from catalogs with generic fallbacks."""
    cache_key: str | None = None
    sig: tuple[tuple[str, int, int], ...] = ()
    doc = catalog
    if doc is None:
        target = resolve_sharded_catalog_path(path)
        cache_key = os.path.abspath(target)
        sig = catalog_mtime_signature(target)
        cached = _LINEAGE_POLICY_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1]
        loaded, err = load_catalog_payload(target)
        doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    raw = doc.get("model_lineage_policy") if isinstance(doc, Mapping) else None
    if not isinstance(raw, Mapping):
        policy = ModelLineagePolicy()
        if cache_key is not None:
            _LINEAGE_POLICY_CACHE[cache_key] = (sig, policy)
        return policy
    sep = str(raw.get("namespace_separator") or "/").strip() or "/"
    policy = ModelLineagePolicy(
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
        local_provider_prefixes=_str_tuple(
            raw.get("local_provider_prefixes"), _DEFAULT_LOCAL_PREFIXES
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
    if cache_key is not None:
        _LINEAGE_POLICY_CACHE[cache_key] = (sig, policy)
    return policy


def _strip_trailing_date(text: str, patterns: Sequence[re.Pattern[str]]) -> str:
    cleaned = text.strip("-")
    for pat in patterns:
        raw_pat = pat.pattern.lstrip("^").rstrip("$")
        cleaned = re.sub(rf"[-_:](?:{raw_pat})$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip("-_:")


def _is_ignorable_suffix_token(token: str, pol: ModelLineagePolicy) -> bool:
    if token in pol.host_tier_suffixes or token in pol.tuning_suffix_tokens:
        return True
    if any(pat.fullmatch(token) for pat in pol.quantization_patterns):
        return True
    return any(pat.fullmatch(token) for pat in pol.date_suffix_patterns)


def normalize_model_lineage(
    upstream_model: str | None,
    *,
    explicit_lineage: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Normalize an upstream model tag/ID into a host-agnostic canonical model lineage."""
    pol = policy or load_model_lineage_policy()
    raw = (explicit_lineage or upstream_model or "").strip()
    if not raw:
        return ""
    if pol.namespace_separator in raw:
        raw = raw.rsplit(pol.namespace_separator, 1)[-1].strip()
    lowered = _strip_trailing_date(raw.lower(), pol.date_suffix_patterns)
    tokens = [tok for tok in re.split(r"[:\-\s]+", lowered) if tok]
    while len(tokens) > 1 and _is_ignorable_suffix_token(tokens[-1], pol):
        tokens.pop()
    normalized_parts: list[str] = []
    for tok in tokens:
        expanded = _LETTER_DIGIT_RE.sub(r"\1-\2", tok.replace("_", "-"))
        normalized_parts.extend(part for part in expanded.split("-") if part)
    while len(normalized_parts) > 1 and _is_ignorable_suffix_token(normalized_parts[-1], pol):
        normalized_parts.pop()
    return "-".join(normalized_parts)


def is_same_model_lineage(
    left_upstream: str | None,
    right_upstream: str | None,
    *,
    policy: ModelLineagePolicy | None = None,
) -> bool:
    """Return True when two upstream model IDs normalize to the same non-empty lineage."""
    pol = policy or load_model_lineage_policy()
    left = normalize_model_lineage(left_upstream, policy=pol)
    right = normalize_model_lineage(right_upstream, policy=pol)
    return bool(left and right and left == right)


def resolve_slot_lineage(
    model: Mapping[str, Any] | None,
    *,
    upstream_override: str | None = None,
    default_upstreams: Mapping[str, str] | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Resolve canonical lineage for a catalog slot with optional runtime override."""
    entry = model if isinstance(model, Mapping) else {}
    explicit = str(entry.get("model_lineage") or "").strip() or None
    slot_id = str(entry.get("model_id") or "").strip()
    upstream = (
        (upstream_override or "").strip()
        or str(entry.get("upstream_model") or "").strip()
        or str((default_upstreams or {}).get(slot_id) or "").strip()
    )
    return normalize_model_lineage(upstream or None, explicit_lineage=explicit, policy=policy)


def canonical_model_family(
    upstream_model: str | None,
    *,
    explicit_family: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Normalize an upstream model ID into its canonical model family stem."""
    pol = policy or load_model_lineage_policy()
    return _core_canonical_model_family(upstream_model, explicit_family=explicit_family, policy=pol)


def is_same_model_family(
    left_upstream: str | None,
    right_upstream: str | None,
    *,
    policy: ModelLineagePolicy | None = None,
) -> bool:
    """Return True when two upstream model IDs share a canonical model family."""
    pol = policy or load_model_lineage_policy()
    return _core_is_same_model_family(left_upstream, right_upstream, policy=pol)


def resolve_slot_family(
    model: Mapping[str, Any] | None,
    *,
    upstream_override: str | None = None,
    default_upstreams: Mapping[str, str] | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Resolve canonical model family for a catalog slot with optional runtime override."""
    entry = model if isinstance(model, Mapping) else {}
    explicit = str(entry.get("model_family") or "").strip() or None
    slot_id = str(entry.get("model_id") or "").strip()
    upstream = (
        (upstream_override or "").strip()
        or str(entry.get("upstream_model") or "").strip()
        or str((default_upstreams or {}).get(slot_id) or "").strip()
    )
    return canonical_model_family(upstream or None, explicit_family=explicit, policy=policy)


def evaluate_slot_pair_diversity(  # noqa: PLR0913
    drafter_model: Mapping[str, Any] | None,
    checker_model: Mapping[str, Any] | None,
    *,
    drafter_upstream: str | None = None,
    checker_upstream: str | None = None,
    allow_same_family: bool = False,
    policy: ModelLineagePolicy | None = None,
) -> list[str]:
    """Run ``distinct_model_family_gate`` on a resolved Drafter/Checker slot pair."""
    d_map = drafter_model if isinstance(drafter_model, Mapping) else {}
    c_map = checker_model if isinstance(checker_model, Mapping) else {}
    d_prov = canonical_provider_key(
        str(d_map.get("provider") or ""),
        slot_id=str(d_map.get("model_id") or "") or None,
        endpoint_url=str(d_map.get("endpoint_url") or "") or None,
        policy=policy,
    )
    c_prov = canonical_provider_key(
        str(c_map.get("provider") or ""),
        slot_id=str(c_map.get("model_id") or "") or None,
        endpoint_url=str(c_map.get("endpoint_url") or "") or None,
        policy=policy,
    )
    d_up = (drafter_upstream or "").strip() or str(d_map.get("upstream_model") or "").strip()
    c_up = (checker_upstream or "").strip() or str(c_map.get("upstream_model") or "").strip()
    return distinct_model_family_check(
        {
            "drafter_provider": d_prov,
            "checker_provider": c_prov,
            "drafter_model": d_up or str(d_map.get("model_id") or "").strip(),
            "checker_model": c_up or str(c_map.get("model_id") or "").strip(),
            "allow_same_family": bool(allow_same_family),
        },
        policy=policy or load_model_lineage_policy(),
    )


def is_local_runtime_host(
    provider: str | None,
    *,
    slot_id: str | None = None,
    endpoint_url: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> bool:
    """Return True when provider, slot_id, or endpoint_url denotes a local runtime host."""
    pol = policy or load_model_lineage_policy()
    ep = (endpoint_url or "").strip()
    if ep and is_loopback_endpoint(ep):
        return True
    prov = (provider or "").strip().lower()
    if not ep and prov in _LOCAL_RUNTIME_PROVIDERS:
        return True
    sid = (slot_id or "").strip().lower()
    return any(
        prov.startswith(prefix) or sid.startswith(f"{prefix}_")
        for prefix in pol.local_provider_prefixes
    )


def canonical_provider_key(
    provider: str | None,
    *,
    slot_id: str | None = None,
    endpoint_url: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Map local/loopback runtimes to ``local_gpu`` and normalize cloud provider names."""
    if is_local_runtime_host(provider, slot_id=slot_id, endpoint_url=endpoint_url, policy=policy):
        return "local_gpu"
    prov = (provider or "").strip().lower()
    return prov if prov and prov != "unspecified" else ""


def derive_runtime_host(
    provider: str | None,
    *,
    slot_id: str | None = None,
    endpoint_url: str | None = None,
    policy: ModelLineagePolicy | None = None,
) -> str:
    """Classify runtime host unifying loopback/local runtimes under ``local_gpu``."""
    if is_local_runtime_host(provider, slot_id=slot_id, endpoint_url=endpoint_url, policy=policy):
        return "local_gpu"
    prov = (provider or "").strip().lower()
    return prov if prov and prov != "unspecified" else "cloud_unknown"


__all__ = [
    "DEFAULT_LINEAGE_POLICY_PATH",
    "ModelLineagePolicy",
    "canonical_local_endpoint",
    "canonical_model_family",
    "canonical_provider_key",
    "catalog_mtime_signature",
    "derive_runtime_host",
    "endpoint_host",
    "evaluate_slot_pair_diversity",
    "is_co_resident_in_vram",
    "is_local_runtime_host",
    "is_loopback_endpoint",
    "is_model_loaded_in_vram",
    "is_same_model_family",
    "is_same_model_lineage",
    "load_model_lineage_policy",
    "load_roster_hygiene_floors",
    "loaded_models_from_runtimes",
    "match_local_model_tag",
    "normalize_model_lineage",
    "resolve_sharded_catalog_path",
    "resolve_slot_family",
    "resolve_slot_lineage",
    "shares_local_loopback_host",
]
