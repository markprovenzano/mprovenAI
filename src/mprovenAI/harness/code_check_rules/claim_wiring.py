"""Confirm dogfood claim verification stays wired into the builder loop.

Reads adapter modules with ``ast`` so ``src/mprovenAI/`` keeps zero ``adapters`` imports.
The semantic cross-check runs inside the dogfood loop at zero token cost.
"""

from __future__ import annotations

import ast
from pathlib import Path

_HELPER = "adapters/dogfood_parts/claim_verification.py"
_LOOP = "adapters/dogfood_parts/loop.py"
_PUBLIC = "verify_execution_claims"
_CALLS = frozenset({"verify_execution_claims", "settle_claim_gate"})


def _parse(path: Path) -> ast.AST | None:
    """Parse ``path`` or return None when the file is unreadable."""
    try:
        return ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return None


def _defines(tree: ast.AST, name: str) -> bool:
    """Return True when ``tree`` defines function ``name``."""
    return any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name
        for node in ast.walk(tree)
    )


def _calls(tree: ast.AST, names: frozenset[str]) -> bool:
    """Return True when ``tree`` calls one of ``names``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if called in names:
                return True
    return False


def claim_vs_execution_wiring_check(base_dir: Path = Path(".")) -> list[str]:
    """Verify the claim helper and its dogfood loop call site stay present."""
    helper, loop = base_dir / _HELPER, base_dir / _LOOP
    if not helper.is_file() or not loop.is_file():
        return [f"{_HELPER}: helper and {_LOOP} call site are both required"]
    helper_tree, loop_tree = _parse(helper), _parse(loop)
    if helper_tree is None or loop_tree is None:
        return ["claim verification modules are parseable Python"]
    errors: list[str] = []
    if not _defines(helper_tree, _PUBLIC):
        errors.append(f"{_HELPER}: expected function {_PUBLIC}")
    if not _calls(loop_tree, _CALLS):
        errors.append(f"{_LOOP}: expected a claim verification call")
    return errors


__all__ = ["claim_vs_execution_wiring_check"]
