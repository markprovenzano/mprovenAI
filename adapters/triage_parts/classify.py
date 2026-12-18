"""Stage-1 classification across dynamically ranked slots."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from .items import IntakeItem
from .json_text import extract_json_object
from .prompts import BUCKETS, classify_prompt

CompleteFn = Callable[[str, str, str], str]


def classify_item(
    item: IntakeItem,
    slots: Sequence[str],
    complete: CompleteFn,
    id_excerpt: str,
) -> dict[str, str]:
    """Assign one bucket by walking ranked slots until a parseable reply arrives."""
    prompt = classify_prompt(item, id_excerpt)
    for slot_id in slots:
        parsed = extract_json_object(complete(slot_id, prompt, "classify"))
        if parsed is None:
            continue
        bucket = str(parsed.get("bucket", "")).strip()
        rationale = str(parsed.get("rationale", "")).strip()
        if bucket in BUCKETS and rationale:
            return {"bucket": bucket, "rationale": rationale, "slot_id": slot_id}
    return {
        "bucket": "skip",
        "rationale": (
            "Classification stayed unresolved, so the idea remains ready for a later batch."
        ),
        "slot_id": "",
    }
