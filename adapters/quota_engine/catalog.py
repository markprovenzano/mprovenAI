"""Declarative provider quota catalog loader, model resolver, and AI Studio cell parser."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene import load_catalog_payload

DEFAULT_PROVIDER_QUOTAS_CATALOG_PATH = Path("catalogs/provider_quotas.json")
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_scarce_rpd_ceiling() -> int:
    doc, err = load_catalog_payload(_REPO_ROOT / DEFAULT_PROVIDER_QUOTAS_CATALOG_PATH)
    pol = doc.get("scarcity_policy") if err is None and isinstance(doc, Mapping) else None
    if isinstance(pol, Mapping) and isinstance(pol.get("scarce_rpd_ceiling"), int):
        return max(1, int(pol["scarce_rpd_ceiling"]))
    raise ValueError("missing declarative scarcity_policy.scarce_rpd_ceiling in catalogs")


@dataclass(frozen=True)
class ScarcityPolicy:
    scarce_rpd_ceiling: int = field(default_factory=_default_scarce_rpd_ceiling)
    utilization_ramp_hours_before_reset: float = 4.0
    interactive_reserve_ratio: float = 0.2
    default_upstream_burst_cooldown_seconds: int = 120


@dataclass(frozen=True)
class OfflineDrainPolicy:
    default_wake_buffer_minutes: int = 15
    default_max_cost_usd: float = 0.0
    allow_post_reset_budget_by_default: bool = False
    default_modes: tuple[str, ...] = ("calibrate", "work", "mixed")
    max_consecutive_infra_errors_per_model: int = 3


@dataclass(frozen=True)
class QuotaWindowSpec:
    window_name: str
    metric: str
    limit: int | None
    reset_policy: str
    window_seconds: int | None = None
    timezone: str | None = None


@dataclass(frozen=True)
class HeaderMappingSpec:
    scope: str
    window_name: str
    field: str


@dataclass(frozen=True)
class LiveStatusProbeSpec:
    url: str
    method: str
    auth_mode: str
    min_refresh_interval_seconds: int


@dataclass(frozen=True)
class ModelOverrideSpec:
    upstream_model: str
    aliases: tuple[str, ...]
    free_tier_supported: bool
    windows: tuple[QuotaWindowSpec, ...]
    notes: str | None = None


@dataclass(frozen=True)
class ProviderQuotaSpec:
    provider_id: str
    tier: str
    limit_scope: str
    count_failed_requests_against_quota: bool
    reset_timezone: str
    account_windows: tuple[QuotaWindowSpec, ...]
    model_default_windows: tuple[QuotaWindowSpec, ...]
    model_overrides: tuple[ModelOverrideSpec, ...]
    header_mapping: Mapping[str, HeaderMappingSpec]
    live_status_probe: LiveStatusProbeSpec | None
    notes: str | None = None
    status: str = "active"
    free_model_id_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class EffectiveModelQuota:
    provider_id: str
    upstream_model: str
    tier: str
    limit_scope: str
    count_failed_requests_against_quota: bool
    reset_timezone: str
    free_tier_supported: bool
    account_windows: tuple[QuotaWindowSpec, ...]
    model_windows: tuple[QuotaWindowSpec, ...]
    header_mapping: Mapping[str, HeaderMappingSpec]
    live_status_probe: LiveStatusProbeSpec | None


def normalize_upstream_model_key(raw: str | None) -> str:
    """Normalize upstream model identifiers, stripping optional ``models/`` prefixes."""
    cleaned = str(raw or "").strip()
    if cleaned.lower().startswith("models/"):
        cleaned = cleaned[len("models/") :].strip()
    return cleaned.lower()


_SI_MULT: dict[str, float] = {"k": 1_000.0, "m": 1_000_000.0, "b": 1_000_000_000.0}
_NUM_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([kmb])?$", re.IGNORECASE)


def _parse_num(raw: str) -> int | None:
    tok = raw.strip().replace(",", "")
    if not tok or tok == "-" or tok.lower() in {"unlimited", "inf", "none", "n/a"}:
        return None
    if (m := _NUM_RE.fullmatch(tok)) is None:
        return None
    return int(round(float(m.group(1)) * _SI_MULT.get((m.group(2) or "").lower(), 1.0)))


def parse_quota_cell(cell: str | None) -> tuple[int | None, int | None]:
    """Parse AI Studio copy-paste strings (``'7 / 14.4K'``, ``'0 / Unlimited'``, ``'-'``)."""
    cleaned = str(cell or "").strip()
    if not cleaned or cleaned == "-":
        return None, None
    if "/" in cleaned:
        left, right = cleaned.split("/", maxsplit=1)
        return _parse_num(left), _parse_num(right)
    return None, _parse_num(cleaned)


def parse_quota_cell_limit(cell: str | None) -> int | None:
    """Extract the integer limit from a quota cell string, or None for Unlimited/absent."""
    return parse_quota_cell(cell)[1]


def _opt_int(raw: Any) -> int | None:
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else None


def _parse_windows(raw: Any, default_tz: str) -> tuple[QuotaWindowSpec, ...]:
    items = raw if isinstance(raw, list) else ()
    return tuple(
        QuotaWindowSpec(
            str(it.get("window_name") or "").strip(),
            str(it.get("metric") or "requests").strip(),
            _opt_int(it.get("limit")),
            str(it.get("reset_policy") or "rolling_seconds").strip(),
            _opt_int(it.get("window_seconds")),
            str(it.get("timezone") or "").strip() or default_tz,
        )
        for it in items
        if isinstance(it, Mapping)
    )


def _parse_headers(raw: Any) -> dict[str, HeaderMappingSpec]:
    items = raw.items() if isinstance(raw, Mapping) else ()
    return {
        k: HeaderMappingSpec(str(cfg.get("scope") or "model").strip(), wn, fd)
        for hdr, cfg in items
        if isinstance(cfg, Mapping)
        and (k := str(hdr).strip().lower())
        and (wn := str(cfg.get("window_name") or "").strip())
        and (fd := str(cfg.get("field") or "").strip())
    }


def _parse_probe(raw: Any) -> LiveStatusProbeSpec | None:
    if not isinstance(raw, Mapping) or not (url := str(raw.get("url") or "").strip()):
        return None
    return LiveStatusProbeSpec(
        url,
        str(raw.get("method") or "GET").strip().upper(),
        str(raw.get("auth_mode") or "bearer").strip().lower(),
        max(1, int(raw.get("min_refresh_interval_seconds") or 300)),
    )


def _parse_str_tuple(raw: Any, *, lower: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    out = [str(x).strip() for x in raw if str(x).strip()]
    return tuple(s.lower() for s in out) if lower else tuple(out)


def _parse_overrides(raw: Any, default_tz: str) -> tuple[ModelOverrideSpec, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        ModelOverrideSpec(
            str(it.get("upstream_model") or "").strip(),
            _parse_str_tuple(it.get("aliases")),
            bool(it.get("free_tier_supported", True)),
            _parse_windows(it.get("windows"), default_tz),
            str(it["notes"]).strip() if it.get("notes") else None,
        )
        for it in raw
        if isinstance(it, Mapping)
    )


def _parse_provider(raw: Mapping[str, Any]) -> ProviderQuotaSpec:
    tz = str(raw.get("reset_timezone") or "UTC").strip() or "UTC"
    return ProviderQuotaSpec(
        str(raw.get("provider_id") or "").strip().lower(),
        str(raw.get("tier") or "free").strip(),
        str(raw.get("limit_scope") or "per_model").strip(),
        bool(raw.get("count_failed_requests_against_quota", False)),
        tz,
        _parse_windows(raw.get("account_windows"), tz),
        _parse_windows(raw.get("model_default_windows"), tz),
        _parse_overrides(raw.get("model_overrides"), tz),
        _parse_headers(raw.get("header_mapping")),
        _parse_probe(raw.get("live_status_probe")),
        str(raw["notes"]).strip() if raw.get("notes") else None,
        str(raw.get("status") or "active").strip(),
        _parse_str_tuple(raw.get("free_model_id_patterns"), lower=True),
    )


class ProviderQuotasCatalog:
    """In-memory normalized view over ``catalogs/provider_quotas.json``."""

    def __init__(
        self,
        *,
        scarcity_policy: ScarcityPolicy,
        offline_drain_policy: OfflineDrainPolicy,
        providers: Mapping[str, ProviderQuotaSpec],
    ) -> None:
        self.scarcity_policy = scarcity_policy
        self.offline_drain_policy = offline_drain_policy
        self._providers = {k.strip().lower(): v for k, v in providers.items() if k.strip()}
        self._override_index: dict[str, dict[str, ModelOverrideSpec]] = {}
        for pid, spec in self._providers.items():
            idx: dict[str, ModelOverrideSpec] = {}
            for ovr in spec.model_overrides:
                idx[normalize_upstream_model_key(ovr.upstream_model)] = ovr
                for alias in ovr.aliases:
                    idx[normalize_upstream_model_key(alias)] = ovr
            self._override_index[pid] = idx

    def list_providers(self) -> list[ProviderQuotaSpec]:
        """Return all cataloged providers in deterministic order."""
        return [self._providers[pid] for pid in sorted(self._providers)]

    def get_provider(self, provider: str | None) -> ProviderQuotaSpec | None:
        """Look up one provider quota spec by canonical provider_id."""
        return self._providers.get(str(provider or "").strip().lower())

    def is_per_model(self, provider: str | None) -> bool:
        """Return True when ``provider`` isolates limits strictly per model."""
        spec = self.get_provider(provider)
        return spec is not None and spec.limit_scope == "per_model"

    def is_free_discovery_model(self, provider: str | None, upstream_model: str | None) -> bool:
        """Return True when ``upstream_model`` satisfies any declared free-model pattern."""
        spec = self.get_provider(provider)
        if spec is None or not spec.free_model_id_patterns:
            return True
        key = normalize_upstream_model_key(upstream_model)
        return any(
            key == pat or key.endswith(pat) or (pat.endswith("/") and key.startswith(pat))
            for pat in spec.free_model_id_patterns
        )

    def resolve(self, provider: str | None, upstream_model: str | None) -> EffectiveModelQuota:
        """Resolve effective account windows, model windows, and free-tier support."""
        pid = str(provider or "").strip().lower() or "unknown"
        mkey = normalize_upstream_model_key(upstream_model)
        if (spec := self._providers.get(pid)) is None:
            return EffectiveModelQuota(
                pid, mkey or "default", "free", "per_model", False, "UTC", True, (), (), {}, None
            )
        ovr = self._override_index.get(pid, {}).get(mkey) if mkey else None
        canon = normalize_upstream_model_key(ovr.upstream_model) if ovr else (mkey or "default")
        return EffectiveModelQuota(
            spec.provider_id,
            canon,
            spec.tier,
            spec.limit_scope,
            spec.count_failed_requests_against_quota,
            spec.reset_timezone,
            ovr.free_tier_supported if ovr else True,
            spec.account_windows,
            ovr.windows if ovr else spec.model_default_windows,
            spec.header_mapping,
            spec.live_status_probe,
        )


def _parse_scarcity(raw: Any) -> ScarcityPolicy:
    base = ScarcityPolicy()
    if not isinstance(raw, Mapping):
        return base
    raw_ceil = _opt_int(raw.get("scarce_rpd_ceiling"))
    return ScarcityPolicy(
        max(1, raw_ceil) if raw_ceil and raw_ceil > 0 else base.scarce_rpd_ceiling,
        max(0.0, float(raw.get("utilization_ramp_hours_before_reset", 4.0))),
        min(1.0, max(0.0, float(raw.get("interactive_reserve_ratio", 0.2)))),
        max(1, int(raw.get("default_upstream_burst_cooldown_seconds") or 120)),
    )


def _parse_drain(raw: Any) -> OfflineDrainPolicy:
    if not isinstance(raw, Mapping):
        return OfflineDrainPolicy()
    return OfflineDrainPolicy(
        max(0, int(raw.get("default_wake_buffer_minutes", 15))),
        max(0.0, float(raw.get("default_max_cost_usd", 0.0))),
        bool(raw.get("allow_post_reset_budget_by_default", False)),
        _parse_str_tuple(raw.get("default_modes")) or ("calibrate", "work", "mixed"),
        max(1, int(raw.get("max_consecutive_infra_errors_per_model") or 3)),
    )


def load_provider_quotas_catalog(
    path: Path | None = None, *, payload: Mapping[str, Any] | None = None
) -> ProviderQuotasCatalog:
    """Load ``catalogs/provider_quotas.json`` (or a supplied payload) into a typed catalog."""
    doc: Mapping[str, Any] = payload if payload is not None else {}
    if payload is None:
        loaded, err = load_catalog_payload(path or DEFAULT_PROVIDER_QUOTAS_CATALOG_PATH)
        doc = loaded if err is None and isinstance(loaded, Mapping) else {}
    raw_provs = doc.get("providers")
    providers = {
        spec.provider_id: spec
        for item in (raw_provs if isinstance(raw_provs, list) else ())
        if isinstance(item, Mapping) and (spec := _parse_provider(item)).provider_id
    }
    return ProviderQuotasCatalog(
        scarcity_policy=_parse_scarcity(doc.get("scarcity_policy")),
        offline_drain_policy=_parse_drain(doc.get("offline_drain_policy")),
        providers=providers,
    )


__all__ = [
    "DEFAULT_PROVIDER_QUOTAS_CATALOG_PATH",
    "EffectiveModelQuota",
    "HeaderMappingSpec",
    "LiveStatusProbeSpec",
    "ModelOverrideSpec",
    "OfflineDrainPolicy",
    "ProviderQuotaSpec",
    "ProviderQuotasCatalog",
    "QuotaWindowSpec",
    "ScarcityPolicy",
    "load_provider_quotas_catalog",
    "normalize_upstream_model_key",
    "parse_quota_cell",
    "parse_quota_cell_limit",
]
