"""Model slot readiness, fallback-chain, and activation checks."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from mprovenAI.harness.catalog_hygiene_checks.shard_loader import load_catalog_payload
from mprovenAI.harness.code_check_rules.secrets_and_pii import validate_secret_ref

VALID_MODEL_ADAPTER_TYPES: frozenset[str] = frozenset(
    {
        "openai_compatible",
        "ollama",
        "litellm",
        "anthropic_native",
        "google_genai",
        "vllm",
        "local_subprocess",
    }
)


VALID_PRIVACY_TIERS: frozenset[str] = frozenset(
    {"local_only", "vpc_isolated", "cloud_zero_retention", "cloud_standard"}
)


LOCAL_ENDPOINT_REQUIRED_ADAPTERS: frozenset[str] = frozenset({"ollama", "vllm"})


def _read_catalog_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Defensively read a JSON object catalog from a single file or domain shard folder."""
    return load_catalog_payload(path)


def _dfs_cycle_error(
    node: str,
    graph: Mapping[str, Sequence[str]],
    visiting: set[str],
    visited: set[str],
) -> str | None:
    """Return a cycle diagnostic when DFS from ``node`` encounters a back-edge."""
    visiting.add(node)
    for target in graph.get(node, ()):
        if target in visiting:
            return f"fallback_chain cycle detected involving {node!r} -> {target!r}"
        if target not in visited:
            nested = _dfs_cycle_error(target, graph, visiting, visited)
            if nested is not None:
                return nested
    visiting.remove(node)
    visited.add(node)
    return None


def _build_fallback_graph(
    models: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Build a validated adjacency graph for model ``fallback_chain`` references."""
    known_ids = {
        str(entry["model_id"]).strip()
        for entry in models
        if isinstance(entry.get("model_id"), str) and str(entry["model_id"]).strip()
    }
    graph: dict[str, list[str]] = {}
    errors: list[str] = []
    for entry in models:
        model_id = str(entry.get("model_id", "")).strip()
        if not model_id:
            continue
        raw_chain = entry.get("fallback_chain", [])
        if not isinstance(raw_chain, list):
            errors.append(f"{model_id}: fallback_chain must be a list")
            continue
        cleaned_targets: list[str] = []
        for target in raw_chain:
            target_id = str(target).strip()
            if target_id not in known_ids:
                errors.append(f"{model_id}: unknown fallback_chain target {target_id!r}")
            else:
                cleaned_targets.append(target_id)
        graph[model_id] = cleaned_targets
    return graph, errors


def find_fallback_chain_issues(models: Sequence[Mapping[str, Any]]) -> list[str]:
    """Verify every model ``fallback_chain`` references known slots and stays acyclic."""
    graph, errors = _build_fallback_graph(models)
    visited: set[str] = set()
    for node in sorted(graph):
        if node in visited:
            continue
        cycle_err = _dfs_cycle_error(node, graph, set(), visited)
        if cycle_err is not None and cycle_err not in errors:
            errors.append(cycle_err)
    return errors


def _validate_one_secret_ref(
    model_id: str,
    label: str,
    secret_ref: Any,
    *,
    is_active: bool,
    adapters: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Validate one ``secret://`` URI against format rules and ``catalogs/secrets.json``."""
    adapter_id, ref_error = validate_secret_ref(secret_ref)
    if ref_error is not None or adapter_id is None:
        return [f"{model_id}: {label} {ref_error}"]
    entry = adapters.get(adapter_id)
    if entry is None:
        return [f"{model_id}: {label} adapter {adapter_id!r} absent from catalogs/secrets.json"]
    if is_active and entry.get("status") != "active":
        return [f"{model_id}: active {label} references non-active secret adapter {adapter_id!r}"]
    return []


def _check_model_secret_ref(
    model_id: str,
    model: Mapping[str, Any],
    *,
    is_active: bool,
    privacy_tier: str,
    secret_adapters_by_id: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Verify ``secret_ref`` and ``endpoint_secret_vars`` format, catalog membership, and status."""
    errors: list[str] = []
    refs: list[tuple[str, Any]] = []
    if (secret_ref := model.get("secret_ref")) is None:
        if is_active and privacy_tier != "local_only":
            errors.append(f"{model_id}: active non-local slot requires a secret:// reference")
    else:
        refs.append(("secret_ref", secret_ref))
    if isinstance(raw_vars := model.get("endpoint_secret_vars"), Mapping):
        refs.extend((f"endpoint_secret_vars[{k!r}]", v) for k, v in sorted(raw_vars.items()))
    for label, ref in refs:
        errors.extend(
            _validate_one_secret_ref(
                model_id, label, ref, is_active=is_active, adapters=secret_adapters_by_id
            )
        )
    return errors


def _check_model_window_and_endpoint(
    model_id: str,
    model: Mapping[str, Any],
    *,
    is_active: bool,
    adapter_type: str,
) -> list[str]:
    """Verify token-window bounds and local endpoint readiness for one model entry."""
    errors: list[str] = []
    ctx_window = model.get("context_window")
    max_in = model.get("max_input_tokens")
    max_out = model.get("max_output_tokens")
    if (
        isinstance(ctx_window, int)
        and isinstance(max_in, int)
        and isinstance(max_out, int)
        and max_in + max_out > ctx_window
    ):
        errors.append(
            f"{model_id}: max_input_tokens ({max_in}) + max_output_tokens ({max_out}) "
            f"exceeds context_window ({ctx_window})"
        )
    endpoint = model.get("endpoint_url")
    if (
        is_active
        and adapter_type in LOCAL_ENDPOINT_REQUIRED_ADAPTERS
        and (not isinstance(endpoint, str) or not endpoint.strip())
    ):
        errors.append(f"{model_id}: active {adapter_type} slot requires endpoint_url")
    return errors


def _check_model_harness_privacy(
    model_id: str,
    model: Mapping[str, Any],
    *,
    privacy_tier: str,
    harness_privacy_by_type: Mapping[str, set[str]] | None,
) -> list[str]:
    """Verify active slots align with at least one harness profile privacy tier."""
    if not harness_privacy_by_type:
        return []
    allowed_types = model.get("allowed_harness_types")
    if not isinstance(allowed_types, list) or not allowed_types:
        return []
    permitted = any(
        privacy_tier in harness_privacy_by_type.get(str(ht).strip(), set()) for ht in allowed_types
    )
    if not permitted:
        return [
            f"{model_id}: privacy_tier {privacy_tier!r} incompatible with "
            f"allowed_harness_types {allowed_types}"
        ]
    return []


def check_model_slot_readiness(
    model: Mapping[str, Any],
    *,
    secret_adapters_by_id: Mapping[str, Mapping[str, Any]],
    harness_privacy_by_type: Mapping[str, set[str]] | None = None,
    require_active_readiness: bool = False,
) -> list[str]:
    """Validate adapter type, privacy tier, token bounds, and ``secret://`` readiness."""
    model_id = str(model.get("model_id", "")).strip() or "<missing_model_id>"
    is_active = require_active_readiness or model.get("status") == "active"
    adapter_type = str(model.get("adapter_type", "")).strip()
    privacy_tier = str(model.get("privacy_tier", "")).strip()

    errors: list[str] = []
    if adapter_type not in VALID_MODEL_ADAPTER_TYPES:
        errors.append(f"{model_id}: unsupported adapter_type {adapter_type!r}")
    if privacy_tier not in VALID_PRIVACY_TIERS:
        errors.append(f"{model_id}: unsupported privacy_tier {privacy_tier!r}")
    errors.extend(
        _check_model_window_and_endpoint(
            model_id,
            model,
            is_active=is_active,
            adapter_type=adapter_type,
        )
    )
    errors.extend(
        _check_model_secret_ref(
            model_id,
            model,
            is_active=is_active,
            privacy_tier=privacy_tier,
            secret_adapters_by_id=secret_adapters_by_id,
        )
    )
    if is_active and privacy_tier in VALID_PRIVACY_TIERS:
        errors.extend(
            _check_model_harness_privacy(
                model_id,
                model,
                privacy_tier=privacy_tier,
                harness_privacy_by_type=harness_privacy_by_type,
            )
        )
    return errors


def _check_redaction_catalog_readiness(
    telemetry_data: Mapping[str, Any],
    input_formats_data: Mapping[str, Any],
) -> list[str]:
    """Confirm active telemetry and input-format catalogs enable secret and PII redaction."""
    errors: list[str] = []
    for entry in telemetry_data.get("telemetry", []):
        if (
            isinstance(entry, Mapping)
            and entry.get("status") == "active"
            and entry.get("redact_pii") is not True
        ):
            tid = entry.get("telemetry_id", "unknown")
            errors.append(f"telemetry {tid!r}: active telemetry entry requires redact_pii=true")
    for entry in input_formats_data.get("input_formats", []):
        if (
            isinstance(entry, Mapping)
            and entry.get("status") == "active"
            and entry.get("redact_secrets") is not True
        ):
            fid = entry.get("format_id", "unknown")
            errors.append(
                f"input_format {fid!r}: active projection profile requires redact_secrets"
            )
    return errors


def _index_harness_privacy_tiers(harnesses_data: Mapping[str, Any]) -> dict[str, set[str]]:
    """Map each harness_type to the union of its allowed_privacy_tiers."""
    by_type: dict[str, set[str]] = {}
    for entry in harnesses_data.get("harnesses", []):
        if not isinstance(entry, Mapping):
            continue
        htype = str(entry.get("harness_type", "")).strip()
        tiers = entry.get("allowed_privacy_tiers", [])
        if htype and isinstance(tiers, list):
            by_type.setdefault(htype, set()).update(
                str(tier).strip() for tier in tiers if isinstance(tier, str)
            )
    return by_type


def model_activation_check(  # noqa: PLR0913
    base_dir: Path = Path("."),
    *,
    models_path: Path | None = None,
    secrets_path: Path | None = None,
    telemetry_path: Path | None = None,
    input_formats_path: Path | None = None,
    harnesses_path: Path | None = None,
) -> list[str]:
    """Verify model adapter readiness, acyclic fallbacks, secrets, and redaction compliance.

    Allows empty or all-planned model catalogs while enforcing readiness invariants
    for both planned and active model entries.
    """
    catalogs = {
        "models": models_path or (base_dir / "catalogs" / "models.json"),
        "secrets": secrets_path or (base_dir / "catalogs" / "secrets.json"),
        "telemetry": telemetry_path or (base_dir / "catalogs" / "telemetry.json"),
        "input_formats": input_formats_path or (base_dir / "catalogs" / "input_formats.json"),
        "harnesses": harnesses_path or (base_dir / "catalogs" / "harnesses.json"),
    }
    loaded: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for name, path in catalogs.items():
        data, err = _read_catalog_json(path)
        if err is not None or data is None:
            errors.append(err or f"unable to read {name} catalog")
        else:
            loaded[name] = data
    if errors:
        return errors

    models = loaded["models"].get("models")
    if not isinstance(models, list):
        return [f"{catalogs['models']}: missing or invalid 'models' array"]
    raw_adapters = loaded["secrets"].get("adapters", [])
    secret_adapters = {
        str(item["id"]).strip(): item
        for item in raw_adapters
        if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip()
    }
    harness_privacy = _index_harness_privacy_tiers(loaded["harnesses"])

    errors.extend(find_fallback_chain_issues(models))
    for entry in models:
        if isinstance(entry, Mapping):
            errors.extend(
                check_model_slot_readiness(
                    entry,
                    secret_adapters_by_id=secret_adapters,
                    harness_privacy_by_type=harness_privacy,
                )
            )
    errors.extend(_check_redaction_catalog_readiness(loaded["telemetry"], loaded["input_formats"]))
    return errors
