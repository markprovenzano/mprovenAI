"""Local environment preflight checks for the development workspace."""

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from pathlib import Path


def _find_venv_python(base_dir: Path) -> Path | None:
    """Return the project-local .venv Python interpreter path when present."""
    for candidate in (
        base_dir / ".venv" / "Scripts" / "python.exe",
        base_dir / ".venv" / "bin" / "python",
    ):
        if candidate.is_file():
            return candidate
    return None


def _find_pre_commit(
    base_dir: Path,
    which_fn: Callable[[str], str | None],
) -> str | None:
    """Return a usable pre-commit executable path from .venv or PATH when present."""
    for candidate in (
        base_dir / ".venv" / "Scripts" / "pre-commit.exe",
        base_dir / ".venv" / "bin" / "pre-commit",
    ):
        if candidate.is_file():
            return str(candidate)
    return which_fn("pre-commit")


def _pythonpath_has_src(raw_pythonpath: str) -> bool:
    """Return True when PYTHONPATH includes the src package root."""
    entries = [item.strip().rstrip("/\\") for item in raw_pythonpath.split(os.pathsep)]
    return any(entry == "src" or entry.endswith(("/src", "\\src")) for entry in entries if entry)


def _is_within_dir(target_path: str, directory: Path) -> bool:
    """Return True when ``target_path`` sits inside ``directory`` without following symlinks."""
    target_abs = Path(os.path.abspath(target_path))
    dir_abs = Path(os.path.abspath(directory))
    try:
        target_abs.relative_to(dir_abs)
    except ValueError:
        return False
    return True


def dev_preflight_check(
    base_dir: Path = Path("."),
    *,
    env: Mapping[str, str] | None = None,
    executable: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Verify local .venv, pre-commit, and required environment variables with clear guidance."""
    active_env = os.environ if env is None else env
    active_exe = sys.executable if executable is None else executable
    findings: list[str] = []

    venv_python = _find_venv_python(base_dir)
    if venv_python is None:
        findings.append(
            "project-local .venv missing: create with 'python -m venv .venv' and "
            "install dev tools via '.venv/Scripts/python.exe -m pip install -e . --group dev'"
        )
    elif not _is_within_dir(active_exe, base_dir / ".venv"):
        findings.append(
            f"active interpreter ({active_exe}) is outside .venv: "
            f"invoke '{venv_python}' for local checks"
        )

    if _find_pre_commit(base_dir, which_fn) is None:
        findings.append(
            "pre-commit executable unavailable: install dev dependencies into .venv via "
            "'pip install -e . --group dev'"
        )

    if active_env.get("PYTHONUTF8") != "1":
        findings.append("PYTHONUTF8=1 is unset: set PYTHONUTF8=1 for consistent UTF-8 reads")

    if not _pythonpath_has_src(active_env.get("PYTHONPATH", "")):
        findings.append(
            "PYTHONPATH omits 'src': set PYTHONPATH=src when running module checks locally"
        )

    return findings
