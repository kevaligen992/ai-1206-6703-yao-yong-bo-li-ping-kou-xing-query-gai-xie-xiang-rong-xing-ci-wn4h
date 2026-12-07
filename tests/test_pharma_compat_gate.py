"""Unit tests for pharmaceutical formulation pH, lyophilization, and closure compatibility gate."""

from __future__ import annotations

import unittest

from glass_vial_query.core import CacheInvalidationRegistry, VialQueryError
from glass_vial_query.pharma_compat_gate import CompatVerdict, PharmaCompatGateService


class TestPharmaCompatGate(unittest.TestCase):
    def test_alkaline_lyophilized_allowed_only_on_class1_borosilicate(self) -> None:
        svc = PharmaCompatGateService()
        ok = svc.evaluate(
            grade_canonical_id="USP_TYPE_I_BORO_50",
            capacity_code="2R",
            neck_finish="13mm钳口",
            requested_stopper_mm=13,
            drug_ph="9.4",
            lyophilization=True,
            autoclave_121c=True,
        )
        self.assertEqual(ok.verdict, CompatVerdict.ALLOWED)
        self.assertEqual(len(ok.blocking_codes), 0)
        self.assertIn("13mm冻干分叉丁基胶塞", ok.recommended_stoppers)

    def test_alkaline_ph_triggers_delamination_block_on_low_borosilicate(self) -> None:
        svc = PharmaCompatGateService()
        blocked = svc.evaluate(
            grade_canonical_id="YBB_BORO_70_LOW",
            capacity_code="20ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="8.6",
            lyophilization=False,
            autoclave_121c=True,
        )
        self.assertEqual(blocked.verdict, CompatVerdict.BLOCKED)
        self.assertIn("ERR_PH_OUT_OF_RANGE", blocked.blocking_codes)
        self.assertIn("ERR_ALKALINE_DELAMINATION_RISK", blocked.blocking_codes)

    def test_lyophilization_blocked_on_molded_and_soda_lime_vials(self) -> None:
        svc = PharmaCompatGateService()
        molded = svc.evaluate(
            grade_canonical_id="USP_TYPE_I_BORO_50",
            capacity_code="50ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="7.0",
            lyophilization=True,
            autoclave_121c=True,
        )
        self.assertEqual(molded.verdict, CompatVerdict.BLOCKED)
        self.assertIn("ERR_LYO_UNSUPPORTED", molded.blocking_codes)

    def test_autoclave_121c_blocked_on_untreated_soda_lime(self) -> None:
        svc = PharmaCompatGateService()
        res = svc.evaluate(
            grade_canonical_id="USP_TYPE_III_SODA_LIME",
            capacity_code="50ML",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="6.5",
            lyophilization=False,
            autoclave_121c=True,
        )
        self.assertEqual(res.verdict, CompatVerdict.BLOCKED)
        self.assertIn("ERR_AUTOCLAVE_UNSUPPORTED", res.blocking_codes)

    def test_neck_and_stopper_diameter_mismatch_blocked(self) -> None:
        svc = PharmaCompatGateService()
        res = svc.evaluate(
            grade_canonical_id="USP_TYPE_I_BORO_50",
            capacity_code="2R",
            neck_finish="20mm压盖",
            requested_stopper_mm=20,
            drug_ph="7.0",
        )
        self.assertEqual(res.verdict, CompatVerdict.BLOCKED)
        self.assertIn("ERR_CLOSURE_DIAMETER_MISMATCH", res.blocking_codes)

    def test_config_hash_invalidation_updates_ph_threshold_and_unknown_grade_raises(self) -> None:
        registry = CacheInvalidationRegistry()
        svc = PharmaCompatGateService(registry=registry)
        before = svc.evaluate(grade_canonical_id="YBB_BORO_70_LOW", drug_ph="7.8", lyophilization=False)
        self.assertEqual(before.verdict, CompatVerdict.ALLOWED)
        cached = svc.evaluate(grade_canonical_id="YBB_BORO_70_LOW", drug_ph="7.8", lyophilization=False)
        self.assertTrue(cached.cache_hit)

        svc.invalidate_cache(
            "hash_v2",
            new_version=2,
            ph_overrides={"YBB_BORO_70_LOW": {"ph_min": "3.8", "ph_max": "7.6"}},
        )
        after = svc.evaluate(grade_canonical_id="YBB_BORO_70_LOW", drug_ph="7.8", lyophilization=False)
        self.assertFalse(after.cache_hit)
        self.assertEqual(after.verdict, CompatVerdict.BLOCKED)
        self.assertIn("ERR_PH_OUT_OF_RANGE", after.blocking_codes)

        with self.assertRaises(VialQueryError) as ctx:
            svc.evaluate(grade_canonical_id="NONEXISTENT_GRADE")
        self.assertEqual(ctx.exception.code, "ERR_UNKNOWN_CANONICAL_GRADE")
