"""Version-fingerprint provenance linking eval scores, traces, and baselines to exact revisions."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from mprovenAI.harness.runtime_policy import redact_payload_values


def _sha256_tag(payload: Any) -> str:
    """Return a deterministic ``sha256:<16-hex>`` fingerprint for ``payload``."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]}"


def compute_prompt_template_hash(
    prompt: str,
    checker_prompt: str = "",
    input_text: str = "",
) -> str:
    """Compute a deterministic fingerprint over one eval case's prompt template fields."""
    return _sha256_tag(
        {
            "prompt": str(prompt or "").strip(),
            "checker_prompt": str(checker_prompt or "").strip(),
            "input_text": str(input_text or "").strip(),
        }
    )


def compute_dataset_revision(cases: Sequence[Mapping[str, Any]]) -> str:
    """Compute a deterministic dataset revision hash over the canonical eval case list."""
    canonical_rows: list[dict[str, Any]] = []
    for case in cases:
        if not isinstance(case, Mapping):
            continue
        canonical_rows.append(
            {
                "case_id": str(case.get("case_id") or "").strip(),
                "suite_id": str(case.get("suite_id") or "").strip(),
                "split": str(case.get("split") or "dev").strip(),
                "kind": str(case.get("kind") or "eval").strip(),
                "prompt_hash": compute_prompt_template_hash(
                    str(case.get("prompt") or ""),
                    str(case.get("checker_prompt") or ""),
                    str(case.get("input_text") or ""),
                ),
                "rubric": case.get("rubric") if isinstance(case.get("rubric"), Mapping) else None,
            }
        )
    canonical_rows.sort(key=lambda row: (row["case_id"], row["suite_id"], row["split"]))
    return _sha256_tag(canonical_rows)


def build_version_provenance(  # noqa: PLR0913
    *,
    model_slot_id: str,
    upstream_model: str | None,
    prompt_template_hash: str,
    dataset_revision: str,
    suite_id: str | None = None,
    case_id: str | None = None,
    split: str | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """Build a schema-valid redacted ``version_provenance`` object for one eval record."""
    clean_up = str(upstream_model).strip() if isinstance(upstream_model, str) else ""
    payload: dict[str, Any] = {
        "prompt_template_hash": str(prompt_template_hash or "").strip() or _sha256_tag(""),
        "model_slot_id": str(model_slot_id or "unknown").strip() or "unknown",
        "upstream_model": clean_up or None,
        "dataset_revision": str(dataset_revision or "").strip() or _sha256_tag([]),
    }
    for key, val in (
        ("suite_id", suite_id),
        ("case_id", case_id),
        ("split", split),
        ("scope", scope),
    ):
        clean = str(val).strip() if isinstance(val, str) else ""
        if clean:
            payload[key] = clean
    return dict(redact_payload_values(payload, redact_pii=True))


def attach_run_version_provenance(
    metric: dict[str, Any],
    case: Mapping[str, Any],
    *,
    dataset_revision: str,
    scope: str | None = None,
    slot_upstreams: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Attach exact prompt, model, and dataset version metadata onto a run metric."""
    prompt_hash = compute_prompt_template_hash(
        str(case.get("prompt") or ""),
        str(case.get("checker_prompt") or ""),
        str(case.get("input_text") or ""),
    )
    slot_id = str(metric.get("base_slot_id") or metric.get("slot_id") or "unknown").strip()
    upstream = (
        metric.get("upstream_model")
        or metric.get("upstream_model_override")
        or (slot_upstreams or {}).get(slot_id)
    )
    metric["version_provenance"] = build_version_provenance(
        model_slot_id=slot_id,
        upstream_model=str(upstream).strip() if upstream else None,
        prompt_template_hash=prompt_hash,
        dataset_revision=dataset_revision,
        suite_id=str(case.get("suite_id") or "").strip() or None,
        case_id=str(case.get("case_id") or "").strip() or None,
        split=str(case.get("split") or "").strip() or None,
        scope=scope,
    )
    return metric


def _collect_model_tags(runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[tuple[str, str | None], dict[str, Any]] = {}
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        prov = run.get("version_provenance")
        prov_map = prov if isinstance(prov, Mapping) else {}
        slot_id = str(
            prov_map.get("model_slot_id") or run.get("base_slot_id") or run.get("slot_id") or ""
        ).strip()
        if not slot_id:
            continue
        raw_up = (
            prov_map.get("upstream_model")
            or run.get("upstream_model")
            or run.get("upstream_model_override")
        )
        up = str(raw_up).strip() if isinstance(raw_up, str) and raw_up.strip() else None
        seen[(slot_id, up)] = {"slot_id": slot_id, "upstream_model": up}
    return [seen[k] for k in sorted(seen, key=lambda pair: (pair[0], pair[1] or ""))]


def build_baseline_version_fingerprint(
    *,
    runs: Sequence[Mapping[str, Any]] = (),
    cases: Sequence[Mapping[str, Any]] = (),
    scope: str = "all",
    dataset_revision: str | None = None,
) -> dict[str, Any]:
    """Assemble aggregate prompt, model, and dataset version metadata for baselines and reports."""
    prompt_hashes = sorted(
        {
            str(prov.get("prompt_template_hash")).strip()
            for run in runs
            if isinstance(run, Mapping)
            and isinstance((prov := run.get("version_provenance")), Mapping)
            and str(prov.get("prompt_template_hash") or "").strip()
        }
    )
    if not prompt_hashes and cases:
        prompt_hashes = sorted(
            {
                compute_prompt_template_hash(
                    str(c.get("prompt") or ""),
                    str(c.get("checker_prompt") or ""),
                    str(c.get("input_text") or ""),
                )
                for c in cases
                if isinstance(c, Mapping)
            }
        )
    rev = (
        str(dataset_revision).strip()
        if isinstance(dataset_revision, str) and dataset_revision.strip()
        else compute_dataset_revision(cases)
    )
    payload: dict[str, Any] = {
        "scope": str(scope or "all").strip().lower() or "all",
        "dataset_revision": rev,
        "prompt_template_hash": _sha256_tag(prompt_hashes),
        "models": _collect_model_tags(runs),
    }
    return dict(redact_payload_values(payload, redact_pii=True))


def detect_version_drift(current: Mapping[str, Any], baseline: Mapping[str, Any]) -> list[str]:
    """Return informational drift notices when prompt, model, or dataset versions changed."""
    cur_vp = current.get("version_provenance")
    base_vp = baseline.get("version_provenance")
    if not isinstance(cur_vp, Mapping) or not isinstance(base_vp, Mapping):
        return []
    notices: list[str] = []
    for field, label in (
        ("dataset_revision", "dataset revision"),
        ("prompt_template_hash", "prompt template hash"),
    ):
        cur_val = str(cur_vp.get(field) or "").strip()
        base_val = str(base_vp.get(field) or "").strip()
        if cur_val and base_val and cur_val != base_val:
            notices.append(f"{label} changed from {base_val} to {cur_val}")
    cur_models = cur_vp.get("models")
    base_models = base_vp.get("models")
    if isinstance(cur_models, list) and isinstance(base_models, list) and cur_models != base_models:
        notices.append("evaluated model slot or upstream_model tags changed since baseline")
    return notices


__all__ = [
    "attach_run_version_provenance",
    "build_baseline_version_fingerprint",
    "build_version_provenance",
    "compute_dataset_revision",
    "compute_prompt_template_hash",
    "detect_version_drift",
]
