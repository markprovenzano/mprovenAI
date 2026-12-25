"""CLI argument registration and extraction for rotating provider-discovery exploration."""

from __future__ import annotations

from typing import Any


def add_eval_exploration_args(
    parser: Any, *, default_split: str, default_max_candidates: int
) -> None:
    """Register rotating provider-discovery exploration flags on an eval_sweep parser."""
    parser.add_argument(
        "--explore-discovered",
        action="store_true",
        help="Sample bounded rotating chat-capable unaccounted models from provider cache.",
    )
    parser.add_argument(
        "--explore-split",
        default=default_split,
        help=f"Capacity split established/explore/recovery (default: {default_split}).",
    )
    parser.add_argument(
        "--explore-max-candidates",
        type=int,
        default=default_max_candidates,
        help=f"Max rotating exploration candidates per sweep (default: {default_max_candidates}).",
    )
    parser.add_argument(
        "--max-per-provider",
        type=int,
        default=None,
        help="Optional cap on sampled exploration candidates per provider.",
    )
    parser.add_argument(
        "--provider-cache", default=None, help="Path to provider_models_cache.json."
    )
    parser.add_argument("--explore-state", default=None, help="Path to explore_state.json.")
    parser.add_argument(
        "--clear-retired-model",
        action="append",
        default=[],
        metavar="PROVIDER|UPSTREAM_MODEL",
        help="Explicitly authorize one reappeared retired model for recovery probing (repeatable).",
    )


def extract_eval_explore_kwargs(
    args: Any, *, default_split: str, default_max_candidates: int
) -> dict[str, Any]:
    """Extract optional exploration keyword arguments from parsed CLI args."""
    if not getattr(args, "explore_discovered", False):
        return {}
    raw_cap = getattr(args, "max_per_provider", None)
    raw_cleared = getattr(args, "clear_retired_model", None) or ()
    return {
        "explore_discovered": True,
        "explore_split": str(getattr(args, "explore_split", default_split)),
        "explore_max_candidates": int(
            getattr(args, "explore_max_candidates", default_max_candidates)
        ),
        "explore_max_per_provider": int(raw_cap) if raw_cap is not None else None,
        "provider_cache_path": getattr(args, "provider_cache", None),
        "explore_state_path": getattr(args, "explore_state", None),
        "cleared_retired_models": [str(m).strip() for m in raw_cleared if str(m).strip()],
    }


__all__ = ["add_eval_exploration_args", "extract_eval_explore_kwargs"]
