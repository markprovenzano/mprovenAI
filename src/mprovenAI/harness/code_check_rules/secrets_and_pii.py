"""Secret, PII, and repository secret-scan checks."""

import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

SECRET_PATTERNS: tuple[tuple[str, str], ...] = (
    ("aws_access_key", r"\bAKIA[0-9A-Z]{16}\b"),
    ("github_pat", r"\bgh[pousr]_[A-Za-z0-9]{36}\b"),
    ("github_fine_grained_pat", r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    ("slack_token", r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b"),
    ("google_api_key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ("openai_api_key", r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}\b"),
    ("openai_legacy_api_key", r"\bsk-[A-Za-z0-9]{32,}\b"),
    ("anthropic_api_key", r"\bsk-ant-(?:api\d{2}|admin\d{2})-[A-Za-z0-9_-]{20,}\b"),
    ("xai_api_key", r"\bxai-[A-Za-z0-9_-]{24,}\b"),
    ("groq_api_key", r"\bgsk_[A-Za-z0-9]{24,}\b"),
    ("nvidia_nim_api_key", r"\bnvapi-[A-Za-z0-9_-]{24,}\b"),
    ("huggingface_token", r"\bhf_[A-Za-z0-9]{24,}\b"),
    ("bearer_token", r"\bBearer\s+[A-Za-z0-9._-]{20,}\b"),
    ("provider_org_id", r"\borg_[A-Za-z0-9]{16,}\b"),
    ("private_key_block", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
)


PII_PATTERNS: tuple[tuple[str, str], ...] = (
    ("email_address", r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    ("us_ssn", r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b"),
    (
        "us_phone_number",
        r"(?<!\d)(?:\+1[-.\s])?(?:\(\d{3}\)[-.\s]?|\d{3}[-.])\d{3}[-.]\d{4}(?!\d)",
    ),
)


SECRET_REF_PATTERN = re.compile(
    r"^secret://([a-z0-9][a-z0-9_-]*)/([a-z0-9][a-z0-9_.-]*)/([A-Za-z0-9][A-Za-z0-9_.-]*)$"
)


SKIP_SCAN_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "node_modules",
    }
)


def scan_text_for_secrets(text: str) -> list[str]:
    """Return matched secret pattern labels found in ``text``. Empty list means clean."""
    hits: list[str] = []
    for label, pattern in SECRET_PATTERNS:
        if re.search(pattern, text):
            hits.append(label)
    return hits


def scan_text_for_pii(text: str) -> list[str]:
    """Return matched PII pattern labels found in ``text``. Empty list means clean."""
    hits: list[str] = []
    for label, pattern in PII_PATTERNS:
        if re.search(pattern, text):
            hits.append(label)
    return hits


def validate_secret_ref(secret_ref: Any) -> tuple[str | None, str | None]:
    """Validate an opaque ``secret://<adapter_id>/<scope>/<key_name>`` URI reference."""
    if not isinstance(secret_ref, str):
        return None, "secret_ref must be a string"
    cleaned = secret_ref.strip()
    if ".." in cleaned or cleaned != secret_ref:
        return None, f"secret_ref has invalid whitespace or traversal: {secret_ref!r}"
    match = SECRET_REF_PATTERN.fullmatch(cleaned)
    if match is None:
        return None, f"secret_ref must use secret://<adapter_id>/<scope>/<key>: {secret_ref!r}"
    return match.group(1), None


def _iter_scannable_files(base_dir: Path) -> list[Path]:
    """Return sorted repository text files excluding VCS and cache directories."""
    files: list[Path] = []
    for path in sorted(base_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(base_dir).parts
        if any(part in SKIP_SCAN_DIRS for part in rel_parts):
            continue
        if path.suffix.lower() in {".pyc", ".pyo", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".whl"}:
            continue
        files.append(path)
    return files


def secret_scan_repository(
    base_dir: Path = Path("."),
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Any = subprocess.run,
) -> list[str]:
    """Scan repository files for hardcoded secrets and invoke gitleaks when available."""
    findings: list[str] = []
    for path in _iter_scannable_files(base_dir):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        matched = scan_text_for_secrets(text)
        if matched:
            rel = path.relative_to(base_dir).as_posix()
            findings.append(f"{rel}: {matched}")

    gitleaks_bin = which_fn("gitleaks")
    if gitleaks_bin is not None:
        proc = run_fn(
            [gitleaks_bin, "detect", "--no-git", "--redact", "--source", str(base_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:300]
            findings.append(f"gitleaks: exit={proc.returncode} {detail}")
    return findings
