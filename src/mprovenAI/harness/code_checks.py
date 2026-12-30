"""Deterministic code, security, boundary, and dependency checks.

Public symbols stay importable from this module. Focused rules live under
``code_check_rules``.
"""

import shutil
import subprocess
from pathlib import Path

from mprovenAI.harness.code_check_rules.anti_hardcoding import (
    ADAPTER_MODEL_BRAND_PATTERNS,
    CATALOG_LOADER_NAMES,
    LIVE_MODEL_NAME_PATTERNS,
    SYNTHETIC_FIXTURE_PREFIXES,
    anti_hardcoding_check,
)
from mprovenAI.harness.code_check_rules.boundaries_and_deps import (
    FIRST_PARTY_ROOTS,
    PROJECTION_RESTRICTED_STDLIB,
    lockfile_and_dependency_check,
    module_boundary_check,
)
from mprovenAI.harness.code_check_rules.canonical_model_naming import (
    build_legacy_slot_alias_map,
    canonical_model_slot_naming_check,
    derive_canonical_model_slot_id,
)
from mprovenAI.harness.code_check_rules.complexity_and_security import (
    UNSAFE_ATTR_CALLS,
    UNSAFE_CALL_NAMES,
    complexity_cap_check,
    module_size_cap_check,
    static_security_scan,
)
from mprovenAI.harness.code_check_rules.curation_cap_ratchet import curation_cap_ratchet_check
from mprovenAI.harness.code_check_rules.distinct_model_family import (
    canonical_model_family,
    distinct_model_family_check,
    distinct_model_family_wiring_check,
    is_same_model_family,
)
from mprovenAI.harness.code_check_rules.model_readiness import (
    LOCAL_ENDPOINT_REQUIRED_ADAPTERS,
    VALID_MODEL_ADAPTER_TYPES,
    VALID_PRIVACY_TIERS,
    check_model_slot_readiness,
    find_fallback_chain_issues,
    model_activation_check,
)
from mprovenAI.harness.code_check_rules.policy_cap_gate import (
    CATALOG_STATIC_KNOB_SUFFIXES,
    POLICY_CAP_NAME_RE,
    SAFETY_INVARIANT_MARKER,
    catalog_static_knob_ratchet_check,
    uncataloged_policy_cap_check,
)
from mprovenAI.harness.code_check_rules.preflight import dev_preflight_check
from mprovenAI.harness.code_check_rules.sandbox_boundary import sandbox_boundary_check
from mprovenAI.harness.code_check_rules.secrets_and_pii import (
    PII_PATTERNS,
    SECRET_PATTERNS,
    SECRET_REF_PATTERN,
    SKIP_SCAN_DIRS,
    scan_text_for_pii,
    scan_text_for_secrets,
    validate_secret_ref,
)
from mprovenAI.harness.code_check_rules.secrets_and_pii import (
    secret_scan_repository as _secret_scan_repository,
)
from mprovenAI.harness.code_check_rules.sprawl_and_doc_budget import (
    count_package_modules,
    package_sprawl_and_doc_budget_check,
)

__all__ = [
    "ADAPTER_MODEL_BRAND_PATTERNS",
    "CATALOG_LOADER_NAMES",
    "CATALOG_STATIC_KNOB_SUFFIXES",
    "FIRST_PARTY_ROOTS",
    "LIVE_MODEL_NAME_PATTERNS",
    "LOCAL_ENDPOINT_REQUIRED_ADAPTERS",
    "PII_PATTERNS",
    "POLICY_CAP_NAME_RE",
    "PROJECTION_RESTRICTED_STDLIB",
    "SAFETY_INVARIANT_MARKER",
    "SECRET_PATTERNS",
    "SECRET_REF_PATTERN",
    "SKIP_SCAN_DIRS",
    "SYNTHETIC_FIXTURE_PREFIXES",
    "UNSAFE_ATTR_CALLS",
    "UNSAFE_CALL_NAMES",
    "VALID_MODEL_ADAPTER_TYPES",
    "VALID_PRIVACY_TIERS",
    "anti_hardcoding_check",
    "build_legacy_slot_alias_map",
    "canonical_model_family",
    "canonical_model_slot_naming_check",
    "catalog_static_knob_ratchet_check",
    "check_model_slot_readiness",
    "complexity_cap_check",
    "count_package_modules",
    "curation_cap_ratchet_check",
    "derive_canonical_model_slot_id",
    "dev_preflight_check",
    "distinct_model_family_check",
    "distinct_model_family_wiring_check",
    "find_fallback_chain_issues",
    "is_same_model_family",
    "lockfile_and_dependency_check",
    "model_activation_check",
    "module_boundary_check",
    "module_size_cap_check",
    "package_sprawl_and_doc_budget_check",
    "sandbox_boundary_check",
    "scan_text_for_pii",
    "scan_text_for_secrets",
    "secret_scan_repository",
    "static_security_scan",
    "uncataloged_policy_cap_check",
    "validate_secret_ref",
]


def secret_scan_repository(base_dir: Path = Path(".")) -> list[str]:
    """Scan repository files for hardcoded secrets and invoke gitleaks when available."""
    return _secret_scan_repository(base_dir, which_fn=shutil.which, run_fn=subprocess.run)
