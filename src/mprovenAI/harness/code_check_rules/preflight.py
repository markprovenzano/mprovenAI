"""Local environment preflight checks for the development workspace."""

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from pathlib import Path


def _find_venv_python_in_dir(venv_dir: Path) -> Path | None:
    """Return the Python interpreter inside ``venv_dir`` across Windows and POSIX layouts."""
    for candidate in (venv_dir / "Scripts" / "python.exe", venv_dir / "bin" / "python"):
        if candidate.is_file():
            return candidate
    return None


def _find_venv_python(base_dir: Path) -> Path | None:
    """Return the project-local .venv Python interpreter path when present."""
    return _find_venv_python_in_dir(base_dir / ".venv")


def _resolve_git_common_dir(base_dir: Path) -> Path | None:
    """Resolve the shared ``.git`` common directory for a linked Git worktree."""
    git_marker = base_dir / ".git"
    if not git_marker.is_file():
        return None
    try:
        raw = git_marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.lower().startswith("gitdir:"):
        return None
    git_dir = Path(raw.split(":", 1)[1].strip())
    if not git_dir.is_absolute():
        git_dir = (base_dir / git_dir).resolve()
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            rel_common = commondir_file.read_text(encoding="utf-8").strip()
        except OSError:
            rel_common = ""
        if rel_common:
            return (git_dir / rel_common).resolve()
    if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
        return git_dir.parent.parent
    return None


def _find_git_common_venv_dir(base_dir: Path) -> Path | None:
    """Return the parent repository ``.venv`` directory when ``base_dir`` is a Git worktree."""
    common_git_dir = _resolve_git_common_dir(base_dir)
    if common_git_dir is None:
        return None
    candidate = common_git_dir.parent / ".venv"
    return candidate if _find_venv_python_in_dir(candidate) is not None else None


def _find_sibling_pre_commit(executable: str) -> str | None:
    """Return a sibling ``pre-commit`` binary next to ``executable`` when present."""
    exe_dir = Path(os.path.abspath(executable)).parent
    for name in ("pre-commit.exe", "pre-commit"):
        candidate = exe_dir / name
        if candidate.is_file():
            return str(candidate)
    return None


def _is_valid_external_venv(active_exe: str) -> bool:
    """Return True when ``active_exe`` resides inside a valid external virtualenv."""
    exe_path = Path(os.path.abspath(active_exe))
    exe_dir = exe_path.parent
    venv_root = exe_dir.parent
    if (venv_root / "pyvenv.cfg").is_file():
        return True
    if (
        os.path.abspath(active_exe) == os.path.abspath(sys.executable)
        and sys.prefix != sys.base_prefix
    ):
        return True
    return (
        exe_dir.name in {"Scripts", "bin"}
        and _find_sibling_pre_commit(active_exe) is not None
        and any("venv" in part.lower() for part in (venv_root.name, *exe_path.parts))
    )


def _find_pre_commit(
    base_dir: Path,
    which_fn: Callable[[str], str | None],
    *,
    active_exe: str | None = None,
    common_venv_dir: Path | None = None,
) -> str | None:
    """Return a usable pre-commit executable path from .venv, active venv, or PATH."""
    roots = [base_dir / ".venv"]
    if common_venv_dir is not None:
        roots.append(common_venv_dir)
    for root in roots:
        for candidate in (root / "Scripts" / "pre-commit.exe", root / "bin" / "pre-commit"):
            if candidate.is_file():
                return str(candidate)
    if (
        active_exe
        and _is_valid_external_venv(active_exe)
        and (sibling := _find_sibling_pre_commit(active_exe))
    ):
        return sibling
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


def _check_venv_interpreter(
    base_dir: Path, active_exe: str, common_venv_dir: Path | None
) -> str | None:
    venv_python = _find_venv_python(base_dir)
    if venv_python is not None:
        if _is_within_dir(active_exe, base_dir / ".venv"):
            return None
        return (
            f"active interpreter ({active_exe}) is outside .venv: "
            f"invoke '{venv_python}' for local checks"
        )
    if common_venv_dir is not None:
        if _is_within_dir(active_exe, common_venv_dir) or _is_valid_external_venv(active_exe):
            return None
        common_py = _find_venv_python_in_dir(common_venv_dir)
        return (
            f"active interpreter ({active_exe}) is outside .venv: "
            f"invoke '{common_py}' for local checks"
        )
    if _is_valid_external_venv(active_exe):
        return None
    return (
        "project-local .venv missing: create with 'python -m venv .venv' and "
        "install dev tools via '.venv/Scripts/python.exe -m pip install -e . --group dev'"
    )


def dev_preflight_check(
    base_dir: Path = Path("."),
    *,
    env: Mapping[str, str] | None = None,
    executable: str | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Verify local or worktree .venv, pre-commit, and required env vars with clear guidance."""
    active_env = os.environ if env is None else env
    active_exe = sys.executable if executable is None else executable
    common_venv_dir = _find_git_common_venv_dir(base_dir)
    findings: list[str] = []

    if venv_finding := _check_venv_interpreter(base_dir, active_exe, common_venv_dir):
        findings.append(venv_finding)

    if (
        _find_pre_commit(base_dir, which_fn, active_exe=active_exe, common_venv_dir=common_venv_dir)
        is None
    ):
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
