"""Stage-1 classification across dynamically ranked slots."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

from .items import IntakeItem
from .json_text import extract_json_object
from .prompts import BUCKETS, classify_prompt

CompleteFn = Callable[[str, str, str], str]

_ARTIFACT_INTAKE_RE = re.compile(r"\bartifact\s+intake\b", re.IGNORECASE)
_OUTBOUND_PRODUCT_RE = re.compile(r"\boutbound_product\b", re.IGNORECASE)
_OUTBOUND_ARTIFACT_RE = re.compile(r"\boutbound_artifact\b", re.IGNORECASE)


def detect_outbound_intake(item: IntakeItem) -> dict[str, str] | None:
    """Deterministically route explicit outbound artifact or product cards off catalog ingest."""
    combined = f"{item.title}\n{item.raw_text}"
    if _OUTBOUND_PRODUCT_RE.search(combined):
        return {
            "bucket": "external_ideas",
            "pipeline_lane": "outbound_product",
            "rationale": "Explicit outbound_product intake card routed outside core catalogs.",
            "slot_id": "deterministic",
        }
    if _ARTIFACT_INTAKE_RE.search(combined) or _OUTBOUND_ARTIFACT_RE.search(combined):
        return {
            "bucket": "external_ideas",
            "pipeline_lane": "outbound_artifact",
            "rationale": "Explicit outbound artifact intake card routed outside core catalogs.",
            "slot_id": "deterministic",
        }
    return None


def classify_item(
    item: IntakeItem,
    slots: Sequence[str],
    complete: CompleteFn,
    id_excerpt: str,
) -> dict[str, str]:
    """Assign one bucket deterministically for outbound cards, else via ranked slots."""
    outbound = detect_outbound_intake(item)
    if outbound is not None:
        return outbound
    prompt = classify_prompt(item, id_excerpt)
    for slot_id in slots:
        parsed = extract_json_object(complete(slot_id, prompt, "classify"))
        if parsed is None:
            continue
        bucket = str(parsed.get("bucket", "")).strip()
        rationale = str(parsed.get("rationale", "")).strip()
        if bucket in BUCKETS and rationale:
            lane = (
                "inbound_core"
                if bucket in {"mprovenai_catalog", "mprovenai_roadmap"}
                else ("external" if bucket == "external_ideas" else "skip")
            )
            return {
                "bucket": bucket,
                "pipeline_lane": lane,
                "rationale": rationale,
                "slot_id": slot_id,
            }
    return {
        "bucket": "skip",
        "pipeline_lane": "skip",
        "rationale": (
            "Classification stayed unresolved, so the idea remains ready for a later batch."
        ),
        "slot_id": "",
    }
