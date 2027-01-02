"""Anti-mock regression proof 5: HTTP 429 soft-upsell guard & declarative AdmissionPolicy."""

from __future__ import annotations

import ast
import json
import unittest
from collections.abc import Mapping
from pathlib import Path

from adapters.eval_parts.faults.failure_reasons import classify_concrete_failure_reason
from adapters.quota_parts.admission_policy import (
    AdmissionPolicy,
    clear_admission_policy_cache,
    load_admission_policy,
)

from mprovenAI.harness.code_check_rules.policy_cap_gate import uncataloged_policy_cap_check
from mprovenAI.harness.code_checks import complexity_cap_check, module_size_cap_check


class TestProof5UpsellGuardAndDeclarativeAdmissionPolicy(unittest.TestCase):
    """HTTP 429 soft upsell stays rate_limit_exceeded; AdmissionPolicy is catalog-loaded < 340L."""

    def test_http_429_soft_upsell_guard_vs_confirmed_billing(self) -> None:
        rate_msg = (
            "Free tier rate limit exceeded (20 requests per minute). "
            "Upgrade your plan to a paid tier for higher RPM."
        )
        self.assertEqual(
            classify_concrete_failure_reason(
                status_code=429, failure_id="rate_limit_exceeded", detail=rate_msg
            ),
            "rate_limit_exceeded",
        )
        self.assertEqual(
            classify_concrete_failure_reason(
                status_code=429, failure_id="billing_required", detail=rate_msg
            ),
            "rate_limit_exceeded",
        )
        self.assertEqual(
            classify_concrete_failure_reason(
                status_code=402,
                failure_id="billing_required",
                detail="Payment required. Upgrade your plan.",
            ),
            "billing_tier_unavailable",
        )
        self.assertEqual(
            classify_concrete_failure_reason(
                status_code=403,
                failure_id="model_unavailable",
                detail="This model requires a paid tier; please upgrade your plan.",
            ),
            "billing_tier_unavailable",
        )

    def test_admission_policy_declarative_defaults_gate_and_line_headroom(self) -> None:
        clear_admission_policy_cache()
        pol_path = Path("adapters/quota_parts/admission_policy.py")
        lines = pol_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(complexity_cap_check([pol_path], max_complexity=10), [])
        self.assertEqual(module_size_cap_check([pol_path], base_dir=Path(".")), [])
        self.assertEqual(uncataloged_policy_cap_check([pol_path], base_dir=Path(".")), [])

        tree = ast.parse("\n".join(lines))
        cls = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AdmissionPolicy"
        )
        inline_nums = [
            stmt.target.id
            for stmt in cls.body
            if isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, int | float)
            and not isinstance(stmt.value.value, bool)
        ]
        self.assertEqual(inline_nums, [])

        res_doc = json.loads(Path("catalogs/resilience.json").read_text(encoding="utf-8"))
        cat_pol = next(
            e["admission_policy"]
            for e in res_doc["resilience"]
            if e.get("status") == "active" and isinstance(e.get("admission_policy"), Mapping)
        )
        default_pol = AdmissionPolicy()
        loaded_pol = load_admission_policy(use_cache=False)
        for key, expected in cat_pol.items():
            self.assertEqual(getattr(default_pol, key), expected, msg=f"default mismatch on {key}")
            self.assertEqual(getattr(loaded_pol, key), expected, msg=f"loaded mismatch on {key}")


if __name__ == "__main__":
    unittest.main()
