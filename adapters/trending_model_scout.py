"""Read-only trending local and open-weight model discovery scout with 24h cache and CLI."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from adapters.contracts import SecretResolver
from adapters.onboarding_parts.trending_normalize import (
    load_catalog_lineage_index,
    load_warehouse_evaluated_index,
    normalize_and_deduplicate_candidates,
)
from adapters.onboarding_parts.trending_sources import (
    DEFAULT_HF_SECRET_REF,
    DEFAULT_TRENDING_TIMEOUT_SECONDS,
    fetch_huggingface_trending,
    fetch_ollama_library,
    fetch_openrouter_models,
)
from adapters.transport import HttpProbeCallable
from mprovenAI.harness.runtime_policy import redact_payload_values

DEFAULT_TRENDING_CACHE_PATH = Path("ledger/trending_models_cache.json")
TRENDING_CACHE_ENV = "MPROVEN_TRENDING_MODELS_CACHE_PATH"
# safety-invariant: 24-hour cache TTL preventing redundant public discovery endpoint polling
DEFAULT_TRENDING_CACHE_TTL_SECONDS = 86_400
# safety-invariant: default local workstation VRAM target for CLI filtering
DEFAULT_VRAM_GB = 32.0
# safety-invariant: bounded default CLI display limit
DEFAULT_RESULT_LIMIT = 15
# safety-invariant: bounded clock-skew tolerance for cache TTL freshness checks
_CLOCK_SKEW_TOLERANCE_SECONDS = 60


def resolve_trending_cache_path(
    cache_path: Path | str | None = None,
    *,
    workspace_root: Path | None = None,
) -> Path | None:
    """Resolve the redacted trending-model cache path strictly outside ``catalogs/``."""
    if cache_path is not None:
        return Path(cache_path)
    if env_path := os.environ.get(TRENDING_CACHE_ENV, "").strip():
        return Path(env_path)
    if "unittest" in sys.modules:
        return None
    return (workspace_root or Path(".")) / DEFAULT_TRENDING_CACHE_PATH


def _guard_outside_catalogs(path: Path) -> None:
    if "catalogs" in [part.lower() for part in path.resolve().parts]:
        raise ValueError(f"trending models cache path must stay outside catalogs/: {path}")


def load_trending_cache(path: Path | None) -> dict[str, Any] | None:
    """Read an existing redacted trending-model cache file, returning None when absent."""
    if path is None or not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def is_trending_cache_fresh(
    cached: Mapping[str, Any] | None,
    *,
    now_epoch: float,
    ttl_seconds: int = DEFAULT_TRENDING_CACHE_TTL_SECONDS,
) -> bool:
    """Return True when ``cached`` contains raw items and sits inside the 24h TTL window."""
    if not isinstance(cached, Mapping) or not isinstance(cached.get("raw_items"), list):
        return False
    raw_epoch = cached.get("fetched_epoch")
    if not isinstance(raw_epoch, int | float) or isinstance(raw_epoch, bool):
        return False
    return (
        -_CLOCK_SKEW_TOLERANCE_SECONDS
        <= (float(now_epoch) - float(raw_epoch))
        < max(1, int(ttl_seconds))
    )


def save_trending_cache(path: Path | None, payload: Mapping[str, Any]) -> None:
    """Atomically write a secret/PII-redacted trending cache strictly outside ``catalogs/``."""
    if path is None:
        return
    _guard_outside_catalogs(path)
    redacted = dict(redact_payload_values(dict(payload), redact_pii=True))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(redacted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _poll_all_sources(  # noqa: PLR0913
    *,
    http_transport: HttpProbeCallable | None,
    secret_resolver: SecretResolver | None,
    preferred_secret_backend: str | None,
    secrets_catalog: Mapping[str, Any] | None,
    environment: str,
    timeout_seconds: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    hf_items, hf_status = fetch_huggingface_trending(
        http_transport=http_transport,
        secret_resolver=secret_resolver,
        preferred_secret_backend=preferred_secret_backend,
        secrets_catalog=secrets_catalog,
        environment=environment,
        timeout_seconds=timeout_seconds,
    )
    ollama_items, ollama_status = fetch_ollama_library(
        http_transport=http_transport,
        timeout_seconds=timeout_seconds,
    )
    or_items, or_status = fetch_openrouter_models(
        http_transport=http_transport,
        timeout_seconds=timeout_seconds,
    )
    return [*hf_items, *ollama_items, *or_items], [hf_status, ollama_status, or_status]


def discover_trending_models(  # noqa: PLR0913
    *,
    workspace_root: Path | str | None = None,
    vram_gb: float = DEFAULT_VRAM_GB,
    limit: int = DEFAULT_RESULT_LIMIT,
    refresh: bool = False,
    include_cataloged: bool = False,
    include_non_chat: bool = False,
    known_fit_only: bool = False,
    preferred_secret_backend: str | None = None,
    secret_resolver: SecretResolver | None = None,
    secrets_catalog: Mapping[str, Any] | None = None,
    models_catalog: Mapping[str, Any] | None = None,
    onboarding_profiles: Mapping[str, Any] | None = None,
    analytics_db_path: Path | str | None = None,
    cache_path: Path | str | None = None,
    ttl_seconds: int = DEFAULT_TRENDING_CACHE_TTL_SECONDS,
    timeout_seconds: int = DEFAULT_TRENDING_TIMEOUT_SECONDS,
    http_transport: HttpProbeCallable | None = None,
    clock: Callable[[], float] | None = None,
    environment: str = "local",
) -> dict[str, Any]:
    """Discover, deduplicate, and rank trending local/open-weight models read-only."""
    root = Path(workspace_root) if workspace_root is not None else Path(".")
    now_epoch = float((clock or time.time)())
    resolved_cache = resolve_trending_cache_path(cache_path, workspace_root=root)
    cached = load_trending_cache(resolved_cache)

    if not refresh and is_trending_cache_fresh(
        cached, now_epoch=now_epoch, ttl_seconds=ttl_seconds
    ):
        assert cached is not None
        raw_items = list(cached.get("raw_items") or ())
        source_statuses = list(cached.get("sources") or ())
        fetched_at_utc = str(cached.get("fetched_at_utc") or "")
        cache_status = "hit"
    else:
        raw_items, source_statuses = _poll_all_sources(
            http_transport=http_transport,
            secret_resolver=secret_resolver,
            preferred_secret_backend=preferred_secret_backend,
            secrets_catalog=secrets_catalog,
            environment=environment,
            timeout_seconds=timeout_seconds,
        )
        fetched_at_utc = datetime.fromtimestamp(now_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        cache_status = "refreshed" if refresh else "miss"
        if any(s.get("status") == "ok" for s in source_statuses):
            save_trending_cache(
                resolved_cache,
                {
                    "version": 1,
                    "ttl_seconds": max(1, int(ttl_seconds)),
                    "fetched_at_utc": fetched_at_utc,
                    "fetched_epoch": round(now_epoch, 3),
                    "sources": source_statuses,
                    "raw_items": raw_items,
                },
            )

    cat_index = load_catalog_lineage_index(
        root, models_catalog=models_catalog, onboarding_profiles=onboarding_profiles
    )
    wh_lineages, wh_keys, wh_checked = load_warehouse_evaluated_index(
        root, analytics_db_path=analytics_db_path
    )
    ranked = normalize_and_deduplicate_candidates(
        raw_items,
        vram_gb=float(vram_gb),
        catalog_index=cat_index,
        warehouse_index=(wh_lineages, wh_keys),
        catalogs_dir=root / "catalogs",
        include_cataloged=bool(include_cataloged),
        include_non_chat=bool(include_non_chat),
        known_fit_only=bool(known_fit_only),
        limit=max(1, int(limit)),
    )
    report: dict[str, Any] = {
        "status": "ok",
        "cache_status": cache_status,
        "cache_path": resolved_cache.as_posix() if resolved_cache is not None else None,
        "ttl_seconds": max(1, int(ttl_seconds)),
        "fetched_at_utc": fetched_at_utc,
        "vram_gb": float(vram_gb),
        "limit": max(1, int(limit)),
        "include_cataloged": bool(include_cataloged),
        "known_fit_only": bool(known_fit_only),
        "warehouse_checked": wh_checked,
        "sources": source_statuses,
        "excluded_counts": ranked["excluded_counts"],
        "excluded_non_chat_by_modality": ranked["excluded_non_chat_by_modality"],
        "total_candidates_matched": ranked["total_candidates_matched"],
        "candidates": ranked["candidates"],
        "catalogs_mutated": False,
    }
    return dict(redact_payload_values(report, redact_pii=True))


def _format_source_statuses(sources: Any) -> str:
    parts = [
        f"{row.get('source', 'source')}={row.get('status', 'unknown')}"
        f"({int(row.get('count') or 0)}"
        f"{', ' + str(row['auth_mode']) if row.get('auth_mode') else ''})"
        for row in (sources if isinstance(sources, list) else ())
        if isinstance(row, Mapping)
    ]
    return ", ".join(parts) if parts else "none"


def _format_fit_cell(row: Mapping[str, Any]) -> str:
    params, vram = row.get("estimated_params_b"), row.get("estimated_vram_gb")
    fit = "fit" if row.get("vram_fit_local") else "unknown"
    if params is None or vram is None:
        return f"? / ? ({fit})"
    return f"{float(params):g}B / ~{float(vram):.1f}GB ({fit})"


def _format_status_cell(row: Mapping[str, Any]) -> str:
    cat = "cataloged" if row.get("already_in_catalog") else "new"
    wh = "evaled" if row.get("already_evaluated_in_warehouse") else "untested"
    return f"{cat}, {wh}"


def format_trending_models_table(report: Mapping[str, Any]) -> str:
    """Render a concise plain-English, secret/PII-redacted table of trending candidates."""
    redacted = dict(redact_payload_values(dict(report), redact_pii=True))
    vram_gb = float(redacted.get("vram_gb") or DEFAULT_VRAM_GB)
    cache_status = str(redacted.get("cache_status") or "miss")
    lines = [
        f"=== mprovenAI Trending Local & Open-Weight Model Scout (<= {vram_gb:g} GB VRAM) ===",
        f"Cache: {cache_status} | Sources: {_format_source_statuses(redacted.get('sources'))}",
    ]
    candidates = redacted.get("candidates")
    if isinstance(candidates, list) and candidates:
        lines.extend(
            [
                f"{'Canonical ID':<34} {'Sources':<22} {'Params / Q4 VRAM':<24} "
                f"{'Status':<19} {'Score':>6}",
                "-" * 109,
            ]
        )
        for row in candidates:
            if not isinstance(row, Mapping):
                continue
            pop = row.get("popularity_signal")
            score = float(pop.get("score") or 0.0) if isinstance(pop, Mapping) else 0.0
            lines.append(
                f"{str(row.get('canonical_id') or '')[:34]:<34} "
                f"{','.join(str(s) for s in (row.get('sources') or ()))[:22]:<22} "
                f"{_format_fit_cell(row)[:24]:<24} "
                f"{_format_status_cell(row)[:19]:<19} {score:>6.2f}"
            )
    else:
        lines.append("Zero matching local/open-weight chat candidates for current filters.")
    excl = redacted.get("excluded_counts")
    if isinstance(excl, Mapping) and any(int(v or 0) > 0 for v in excl.values()):
        unk = int(excl.get("unknown_vram") or 0)
        unk_part = f", unknown_vram={unk}" if unk > 0 else ""
        lines.append(
            f"Filtered: non_chat={int(excl.get('non_chat_modality') or 0)}, "
            f"over_vram={int(excl.get('over_vram') or 0)}{unk_part}, "
            f"cataloged={int(excl.get('already_in_catalog') or 0)}"
        )
    lines.append(f"Catalogs mutated: {bool(redacted.get('catalogs_mutated', False))}")
    return "\n".join(lines)


def add_discover_trending_parser(verbs: Any) -> None:
    """Register the ``discover-trending`` verb on ``adapters.cli``."""
    p = verbs.add_parser(
        "discover-trending",
        help="Scout trending local and open-weight models read-only across public feeds.",
    )
    p.add_argument("--vram-gb", type=float, default=DEFAULT_VRAM_GB, metavar="GB")
    p.add_argument("--limit", type=int, default=DEFAULT_RESULT_LIMIT, metavar="N")
    for flag in ("--refresh", "--include-cataloged", "--known-fit-only", "--no-prompt"):
        p.add_argument(flag, action="store_true")
    p.add_argument("--secret-backend", default=None, metavar="ADAPTER_ID")
    p.add_argument("--json", action="store_true", dest="json_output")


def handle_discover_trending(args: argparse.Namespace) -> int:
    """Dispatch ``python -m adapters.cli discover-trending``."""
    report = discover_trending_models(
        vram_gb=float(getattr(args, "vram_gb", DEFAULT_VRAM_GB)),
        limit=int(getattr(args, "limit", DEFAULT_RESULT_LIMIT)),
        refresh=bool(getattr(args, "refresh", False)),
        include_cataloged=bool(getattr(args, "include_cataloged", False)),
        known_fit_only=bool(getattr(args, "known_fit_only", False)),
        preferred_secret_backend=getattr(args, "secret_backend", None),
    )
    out = (
        json.dumps(report, indent=2, sort_keys=True)
        if getattr(args, "json_output", False)
        else format_trending_models_table(report)
    )
    print(out)
    return 0


__all__ = [
    "DEFAULT_HF_SECRET_REF",
    "DEFAULT_RESULT_LIMIT",
    "DEFAULT_TRENDING_CACHE_PATH",
    "DEFAULT_TRENDING_CACHE_TTL_SECONDS",
    "DEFAULT_TRENDING_TIMEOUT_SECONDS",
    "DEFAULT_VRAM_GB",
    "TRENDING_CACHE_ENV",
    "add_discover_trending_parser",
    "discover_trending_models",
    "format_trending_models_table",
    "handle_discover_trending",
    "is_trending_cache_fresh",
    "load_trending_cache",
    "resolve_trending_cache_path",
    "save_trending_cache",
]
