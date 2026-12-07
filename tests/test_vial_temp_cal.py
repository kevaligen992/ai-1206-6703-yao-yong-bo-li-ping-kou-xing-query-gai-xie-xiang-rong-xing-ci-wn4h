"""Unit tests for shifted LogSumExp, Decimal unity, ECE calibration, and OOD energy gate."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from glass_vial_query.core import VialQueryError
from glass_vial_query.vial_temp_cal import OodVerdict, VialCalibrationService


class TestVialTempCal(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = VialCalibrationService()

    def test_extreme_positive_and_negative_logits_stability(self) -> None:
        extreme_pos = [500.0, 498.5, -500.0, 496.0]
        res_pos = self.svc.assess(extreme_pos, domain_token_count=3, query_text="2R 中硼硅西林瓶")
        self.assertTrue(math.isfinite(res_pos.log_sum_exp))
        self.assertTrue(math.isfinite(res_pos.helmholtz_free_energy))
        self.assertEqual(res_pos.probability_sum, Decimal("1.000000000000"))

        extreme_neg = [-800.0, -799.0, -802.5]
        res_neg = self.svc.assess(extreme_neg, domain_token_count=2, query_text="10R 管制瓶")
        self.assertTrue(math.isfinite(res_neg.log_sum_exp))
        self.assertEqual(res_neg.probability_sum, Decimal("1.000000000000"))

    def test_decimal_oracle_parity_within_tolerance(self) -> None:
        for logits in ([500.0, 498.5, -500.0, 496.0], [-120.0, -118.0, -125.0], [3.6, 2.2, 0.8, -0.4]):
            ok, max_diff = self.svc.verify_decimal_oracle_parity(logits, atol=1e-6)
            self.assertTrue(ok, f"Max diff {max_diff} exceeded 1e-6 for {logits}")

    def test_decimal_unity_largest_remainder_conservation(self) -> None:
        res = self.svc.assess([1.0, 1.0, 1.0], domain_token_count=2, query_text="20ml 中硼硅西林瓶")
        self.assertEqual(len(res.probabilities), 3)
        self.assertEqual(sum(res.probabilities, Decimal(0)), Decimal("1.000000000000"))
        self.assertEqual(res.probability_sum, Decimal("1.000000000000"))

    def test_temperature_scaling_reduces_ece_on_overconfident_batch(self) -> None:
        # Overconfident miscalibrated logits: softmax at T=1 gives ~0.99 confidence while ~60% accurate.
        logits_batch = [
            [6.0, 1.0, 0.0],
            [6.0, 1.0, 0.0],
            [6.0, 1.0, 0.0],
            [1.0, 6.0, 0.0],
            [0.0, 6.0, 1.0],
            [1.0, 0.0, 6.0],
            [6.0, 1.0, 0.0],
            [6.0, 1.0, 0.0],
            [0.0, 1.0, 6.0],
            [1.0, 6.0, 0.0],
        ]
        labels = [0, 0, 1, 1, 0, 2, 0, 2, 2, 0]
        metrics = self.svc.fit_calibration(logits_batch, labels)
        self.assertTrue(metrics.ece_reduced)
        self.assertLess(metrics.calibrated_ece, metrics.uncalibrated_ece)
        self.assertGreater(metrics.fitted_temperature, 1.0)

    def test_helmholtz_free_energy_rejects_non_pharma_ood_query(self) -> None:
        in_domain = self.svc.assess([4.1, 2.9, 1.1, 0.2], domain_token_count=3, query_text="20ml 中硼硅西林瓶 20mm压盖")
        self.assertFalse(in_domain.is_ood)
        self.assertEqual(in_domain.ood_verdict, OodVerdict.IN_DOMAIN)

        ood_query = self.svc.assess([0.9, 0.85, 0.8, 0.78], domain_token_count=0, query_text="304不锈钢双层保温杯")
        self.assertTrue(ood_query.is_ood)
        self.assertEqual(ood_query.ood_verdict, OodVerdict.OOD_REJECTED)
        self.assertIn("OOD_NON_PHARMA_CONTAINER", ood_query.reason_codes)

    def test_invalid_logits_and_temperature_rejected(self) -> None:
        with self.assertRaises(VialQueryError) as ctx_empty:
            self.svc.assess([])
        self.assertEqual(ctx_empty.exception.code, "ERR_EMPTY_LOGITS")

        with self.assertRaises(VialQueryError) as ctx_nan:
            self.svc.assess([1.0, float("nan")])
        self.assertEqual(ctx_nan.exception.code, "ERR_NON_FINITE_LOGIT")

        with self.assertRaises(VialQueryError) as ctx_temp:
            self.svc.assess([1.0, 2.0], temperature_override=0.0)
        self.assertEqual(ctx_temp.exception.code, "ERR_INVALID_TEMPERATURE")
