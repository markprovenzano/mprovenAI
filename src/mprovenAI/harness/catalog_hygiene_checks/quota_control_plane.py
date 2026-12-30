"""Pure-stdlib deterministic gate enforcing provider quota control-plane invariants."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload

MODELS_CATALOG_REL = Path("catalogs/models.json")
PROVIDER_QUOTAS_REL = Path("catalogs/provider_quotas.json")

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_LOCAL_PROVIDERS: frozenset[str] = frozenset(
    {"local", "local_gpu", "local_cpu", "ollama", "vllm", "llama_cpp", "lm_studio"}
)
_LOCAL_PREFIXES: tuple[str, ...] = ("local", "workstation")
_STDLIB_US_IANA_ZONES: frozenset[str] = frozenset(
    {"america/los_angeles", "america/denver", "america/chicago", "america/new_york"}
)


def _is_loopback_url(endpoint_url: str | None) -> bool:
    raw = str(endpoint_url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    host = (parsed.hostname or "").strip().lower()
    return host in _LOOPBACK_HOSTS


def _canonical_provider(model: Mapping[str, Any]) -> str:
    ep = str(model.get("endpoint_url") or "").strip()
    prov = str(model.get("provider") or "").strip().lower()
    sid = str(model.get("model_id") or "").strip().lower()
    if _is_loopback_url(ep):
        return "local_gpu"
    if not ep and prov in _LOCAL_PROVIDERS:
        return "local_gpu"
    if any(prov.startswith(pfx) or sid.startswith(f"{pfx}_") for pfx in _LOCAL_PREFIXES):
        return "local_gpu"
    return prov


def is_valid_iana_timezone(tz_name: str | None) -> bool:
    """Return True when ``tz_name`` resolves via ``ZoneInfo`` or stdlib US DST IANA names."""
    cleaned = str(tz_name or "").strip()
    if not cleaned:
        return False
    if cleaned.upper() in {"UTC", "ETC/UTC"}:
        return True
    try:
        ZoneInfo(cleaned)
        return True
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return cleaned.lower() in _STDLIB_US_IANA_ZONES


def _mapping_list(raw: Any) -> list[Mapping[str, Any]]:
    return [item for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []


def _iter_provider_windows(provider: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    found: list[tuple[str, Mapping[str, Any]]] = [
        (section, win)
        for section in ("account_windows", "model_default_windows")
        for win in _mapping_list(provider.get(section))
    ]
    for ovr in _mapping_list(provider.get("model_overrides")):
        mname = str(ovr.get("upstream_model") or "<override>")
        found.extend(
            (f"model_overrides[{mname}]", win) for win in _mapping_list(ovr.get("windows"))
        )
    return found


def _check_providers_catalog(
    providers: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Mapping[str, Any]], list[str]]:
    by_id: dict[str, Mapping[str, Any]] = {}
    errors: list[str] = []
    for entry in providers:
        pid = str(entry.get("provider_id") or "").strip().lower()
        if not pid:
            errors.append("provider_quotas.json: provider entry missing provider_id")
            continue
        by_id[pid] = entry
        scope = str(entry.get("limit_scope") or "").strip()
        acct = entry.get("account_windows")
        acct_list = acct if isinstance(acct, list) else []
        if scope == "per_model" and acct_list:
            errors.append(
                f"provider_quotas.json ({pid}): per_model provider must keep account_windows == []"
            )
        if scope == "account_wide" and not acct_list:
            errors.append(
                f"provider_quotas.json ({pid}): account_wide provider requires non-empty "
                "account_windows"
            )
        for loc, win in _iter_provider_windows(entry):
            if str(win.get("reset_policy") or "").strip() != "calendar_midnight_tz":
                continue
            wname = str(win.get("window_name") or "<window>")
            tz = win.get("timezone")
            if not isinstance(tz, str) or not is_valid_iana_timezone(tz):
                errors.append(
                    f"provider_quotas.json ({pid}.{loc}.{wname}): calendar_midnight_tz window "
                    f"requires valid IANA timezone, got {tz!r}"
                )
    return by_id, errors


def _check_models_against_providers(
    models: Sequence[Mapping[str, Any]],
    providers_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    errors: list[str] = []
    for slot in models:
        sid = str(slot.get("model_id") or "<unknown>").strip()
        status = str(slot.get("status") or "").strip().lower()
        cprov = _canonical_provider(slot)
        pspec = providers_by_id.get(cprov)
        if status == "active" and pspec is None:
            errors.append(
                f"catalogs/models.json ({sid}): active model canonical provider {cprov!r} "
                "is absent from catalogs/provider_quotas.json"
            )
        raw_pool = slot.get("quota_pool_key")
        has_pool = isinstance(raw_pool, str) and bool(raw_pool.strip())
        if has_pool and pspec is not None:
            scope = str(pspec.get("limit_scope") or "").strip()
            if scope in {"per_model", "unlimited"}:
                errors.append(
                    f"catalogs/models.json ({sid}): slot under {scope} provider {cprov!r} "
                    f"must omit quota_pool_key (found {raw_pool!r})"
                )
    return errors


def _load_doc(
    explicit: Mapping[str, Any] | None, path: Path, label: str
) -> tuple[Mapping[str, Any] | None, str | None]:
    if explicit is not None:
        return explicit, None
    doc, err = load_catalog_payload(path)
    if err is not None or not isinstance(doc, Mapping):
        return None, f"provider_quota_control_plane_gate: {err or f'unable to load {label}'}"
    return doc, None


def validate_provider_quota_control_plane(
    base_dir: Path = Path("."),
    *,
    models_payload: Mapping[str, Any] | None = None,
    provider_quotas_payload: Mapping[str, Any] | None = None,
) -> list[str]:
    """Validate provider_quotas.json and catalogs/models.json control-plane invariants."""
    root = Path(base_dir)
    pq_doc, pq_err = _load_doc(
        provider_quotas_payload, root / PROVIDER_QUOTAS_REL, "provider_quotas.json"
    )
    if pq_err or pq_doc is None:
        return [pq_err or "provider_quota_control_plane_gate: missing provider_quotas.json"]
    raw_providers = pq_doc.get("providers")
    if not isinstance(raw_providers, list) or not raw_providers:
        return ["provider_quota_control_plane_gate: provider_quotas.json missing providers array"]
    m_doc, m_err = _load_doc(models_payload, root / MODELS_CATALOG_REL, "models.json")
    if m_err or m_doc is None:
        return [m_err or "provider_quota_control_plane_gate: missing models.json"]
    raw_models = m_doc.get("models")
    if not isinstance(raw_models, list):
        return ["provider_quota_control_plane_gate: catalogs/models.json missing models array"]
    providers_by_id, errors = _check_providers_catalog(_mapping_list(raw_providers))
    errors.extend(_check_models_against_providers(_mapping_list(raw_models), providers_by_id))
    return errors


__all__ = [
    "MODELS_CATALOG_REL",
    "PROVIDER_QUOTAS_REL",
    "is_valid_iana_timezone",
    "validate_provider_quota_control_plane",
]
