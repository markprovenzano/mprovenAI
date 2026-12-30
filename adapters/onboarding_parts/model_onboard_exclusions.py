"""Provider-scoped catalog, onboarding-profile, and retired-model exclusion helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.model_check_parts.model_lineage import canonical_provider_key, normalize_model_lineage
from adapters.onboarding_parts.provider_cache import norm_model_key
from mprovenAI.harness.catalog_hygiene import load_catalog_payload
from mprovenAI.harness.code_checks import build_legacy_slot_alias_map

_ENV_DEFAULT_RE = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-([^}]*)\}")


def expand_env_default_expr(raw: str) -> str:
    """Expand ``${VAR:-default}`` placeholders to their declared fallback value."""
    return _ENV_DEFAULT_RE.sub(r"\1", raw).strip()


def canonical_onboard_provider(
    provider: Any,
    *,
    slot_id: str | None = None,
    endpoint_url: str | None = None,
) -> str:
    """Normalize local runtimes under ``local_gpu`` while keeping cloud providers distinct."""
    raw = str(provider or "").strip()
    return canonical_provider_key(raw, slot_id=slot_id, endpoint_url=endpoint_url) or raw.lower()


@dataclass(frozen=True)
class CatalogExclusionIndex:
    """Provider-scoped catalog and retired model exclusions plus existing slot IDs."""

    catalog_model_ids: frozenset[str]
    provider_lineages: frozenset[tuple[str, str]]
    provider_model_keys: frozenset[tuple[str, str]]

    def is_excluded(self, provider: str, upstream_model: str, canonical_lineage: str = "") -> bool:
        """Return True when ``(provider, upstream_model)`` matches a catalog slot or tombstone."""
        expanded = expand_env_default_expr(upstream_model)
        raw_key, exp_key = norm_model_key(upstream_model), norm_model_key(expanded)
        if raw_key in self.catalog_model_ids or exp_key in self.catalog_model_ids:
            return True
        prov = canonical_onboard_provider(provider)
        if (prov, raw_key) in self.provider_model_keys or (
            prov,
            exp_key,
        ) in self.provider_model_keys:
            return True
        lin = canonical_lineage.strip().lower() or normalize_model_lineage(expanded)
        return bool(lin and (prov, lin) in self.provider_lineages)


def _record_provider_model(
    prov: str,
    raw_value: Any,
    *,
    lineages: set[tuple[str, str]],
    model_keys: set[tuple[str, str]],
) -> None:
    if not prov or not isinstance(raw_value, str) or not raw_value.strip():
        return
    expanded = expand_env_default_expr(raw_value)
    for variant in (raw_value.strip(), expanded):
        if key := norm_model_key(variant):
            model_keys.add((prov, key))
        if lin := normalize_model_lineage(variant):
            lineages.add((prov, lin))


def _record_legacy_exclusions(
    doc: Mapping[str, Any],
    *,
    model_ids: set[str],
    slot_providers: dict[str, str],
) -> None:
    for legacy_id, canonical_id in build_legacy_slot_alias_map(doc).items():
        if norm_legacy := norm_model_key(legacy_id):
            model_ids.add(norm_legacy)
        if canonical_id in slot_providers and legacy_id not in slot_providers:
            slot_providers[legacy_id] = slot_providers[canonical_id]


def _collect_models_catalog_exclusions(
    workspace_root: Path,
    *,
    model_ids: set[str],
    lineages: set[tuple[str, str]],
    model_keys: set[tuple[str, str]],
) -> dict[str, str]:
    slot_providers: dict[str, str] = {}
    doc, err = load_catalog_payload(workspace_root / "catalogs" / "models.json")
    if err is not None or not isinstance(doc, Mapping):
        return slot_providers
    for entry in doc.get("models") or ():
        if not isinstance(entry, Mapping):
            continue
        mid = str(entry.get("model_id") or "").strip()
        ep = str(entry.get("endpoint_url") or "").strip() or None
        prov = canonical_onboard_provider(
            entry.get("provider"), slot_id=mid or None, endpoint_url=ep
        )
        if mid:
            model_ids.add(norm_model_key(mid))
            if prov:
                slot_providers[mid] = prov
        for field in ("upstream_model", "model_lineage"):
            _record_provider_model(prov, entry.get(field), lineages=lineages, model_keys=model_keys)
        inline_prof = entry.get("onboarding_profile")
        if isinstance(inline_prof, Mapping):
            _record_provider_model(
                prov,
                inline_prof.get("default_upstream_model"),
                lineages=lineages,
                model_keys=model_keys,
            )
    _record_legacy_exclusions(doc, model_ids=model_ids, slot_providers=slot_providers)
    return slot_providers


def _collect_profile_and_retired_exclusions(
    workspace_root: Path,
    slot_providers: Mapping[str, str],
    *,
    lineages: set[tuple[str, str]],
    model_keys: set[tuple[str, str]],
) -> None:
    prof_doc, prof_err = load_catalog_payload(
        workspace_root / "catalogs" / "onboarding_profiles.json"
    )
    if prof_err is None and isinstance(prof_doc, Mapping):
        for profile in prof_doc.get("profiles") or ():
            if (
                isinstance(profile, Mapping)
                and str(profile.get("entity_catalog") or "").strip() == "models.json"
                and (prov := slot_providers.get(str(profile.get("entity_id") or "").strip()))
            ):
                _record_provider_model(
                    prov,
                    profile.get("default_upstream_model"),
                    lineages=lineages,
                    model_keys=model_keys,
                )
    ret_doc, ret_err = load_catalog_payload(workspace_root / "catalogs" / "models_retired.json")
    if ret_err is None and isinstance(ret_doc, Mapping):
        for entry in ret_doc.get("retired_models") or ():
            if isinstance(entry, Mapping):
                sid = str(entry.get("slot_id") or "").strip() or None
                prov = canonical_onboard_provider(entry.get("provider"), slot_id=sid)
                _record_provider_model(
                    prov, entry.get("upstream_model"), lineages=lineages, model_keys=model_keys
                )


def build_catalog_exclusion_index(workspace_root: Path) -> CatalogExclusionIndex:
    """Build provider-scoped exclusions across models, onboarding profiles, and tombstones."""
    model_ids: set[str] = set()
    lineages: set[tuple[str, str]] = set()
    model_keys: set[tuple[str, str]] = set()
    slot_providers = _collect_models_catalog_exclusions(
        workspace_root, model_ids=model_ids, lineages=lineages, model_keys=model_keys
    )
    _collect_profile_and_retired_exclusions(
        workspace_root, slot_providers, lineages=lineages, model_keys=model_keys
    )
    return CatalogExclusionIndex(
        catalog_model_ids=frozenset(model_ids),
        provider_lineages=frozenset(lineages),
        provider_model_keys=frozenset(model_keys),
    )


def aggregate_dossier_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate dossier rows per ``(canonical_provider, normalized_upstream_model)``."""
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        slot = str(row.get("slot_id") or "").strip() or None
        prov = canonical_onboard_provider(row.get("provider"), slot_id=slot)
        up = str(row["upstream_model"]).strip()
        key = (prov, norm_model_key(up))
        if not prov or not key[1]:
            continue
        acc = grouped.setdefault(
            key,
            {
                "provider": prov,
                "upstream_model": up,
                "canonical_lineage": row["canonical_lineage"],
                "sample_count": 0,
                "weighted_pass": 0.0,
                "last_evaluated_at": None,
            },
        )
        acc["sample_count"] += int(row["sample_count"])
        acc["weighted_pass"] += int(row["sample_count"]) * float(row["pass_rate"])
        obs = row.get("last_evaluated_at")
        if obs and (acc["last_evaluated_at"] is None or str(obs) > str(acc["last_evaluated_at"])):
            acc["last_evaluated_at"] = str(obs)
    return list(grouped.values())


__all__ = [
    "CatalogExclusionIndex",
    "aggregate_dossier_rows",
    "build_catalog_exclusion_index",
    "canonical_onboard_provider",
    "expand_env_default_expr",
]
