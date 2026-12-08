"""单元测试：srm_chi_detector 卡方检验与稳定 LogSumExp 后验风险评分。"""

from __future__ import annotations

import math
import unittest

from freight_bid_ab.core.ab_wal_store import FreightABError
from freight_bid_ab.srm_chi_detector.contracts import SRMPolicy
from freight_bid_ab.srm_chi_detector.service import SRMChiDetectorService


class TestSRMChiDetector(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = SRMChiDetectorService(policy=SRMPolicy(alpha=0.001, min_total_samples=50))
        self.ratios = {
            "exp_baseline_pricing": 0.50,
            "exp_dynamic_surge_bid": 0.30,
            "exp_backhaul_discount": 0.20,
        }

    def test_balanced_traffic_passes_chi_square_without_srm(self) -> None:
        res = self.svc.detect(
            layer_id="layer_quote_pricing",
            expected_ratios=self.ratios,
            observed_counts={
                "exp_baseline_pricing": 5012,
                "exp_dynamic_surge_bid": 2995,
                "exp_backhaul_discount": 1993,
            },
        )
        self.assertFalse(res.is_srm)
        self.assertFalse(res.should_trip)
        self.assertEqual(res.risk_level, "HEALTHY")
        self.assertGreater(res.p_value, 0.5)

    def test_severe_ratio_mismatch_triggers_srm_and_trip_recommendation(self) -> None:
        res = self.svc.detect(
            layer_id="layer_quote_pricing",
            expected_ratios=self.ratios,
            observed_counts={
                "exp_baseline_pricing": 6120,
                "exp_dynamic_surge_bid": 1840,
                "exp_backhaul_discount": 2040,
            },
        )
        self.assertTrue(res.is_srm)
        self.assertTrue(res.should_trip)
        self.assertEqual(res.risk_level, "SEVERE_SRM")
        self.assertLess(res.p_value, 1e-10)
        self.assertGreater(res.severe_posterior_risk, 0.99)

    def test_logsumexp_and_softmax_stable_on_extreme_positive_and_negative_500(self) -> None:
        extreme_pos = [500.0, 501.0, 499.0]
        lse_pos = self.svc.logsumexp(extreme_pos)
        probs_pos = self.svc.softmax(extreme_pos)
        self.assertTrue(math.isfinite(lse_pos))
        self.assertAlmostEqual(sum(probs_pos), 1.0, places=10)
        self.assertGreater(probs_pos[1], probs_pos[0])

        extreme_neg = [-500.0, -502.0, -505.0]
        lse_neg = self.svc.logsumexp(extreme_neg)
        probs_neg = self.svc.softmax(extreme_neg)
        self.assertTrue(math.isfinite(lse_neg))
        self.assertAlmostEqual(sum(probs_neg), 1.0, places=10)
        self.assertTrue(all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in probs_neg))

    def test_posterior_risk_handles_extreme_log_likelihood_ratios_without_nan(self) -> None:
        res = self.svc.detect(
            layer_id="layer_quote_pricing",
            expected_ratios=self.ratios,
            observed_counts={
                "exp_baseline_pricing": 6000,
                "exp_dynamic_surge_bid": 2000,
                "exp_backhaul_discount": 2000,
            },
            override_log_likelihoods={
                "balanced": -520.0,
                "mild_drift": -500.0,
                "severe_mismatch": 510.0,
            },
        )
        self.assertTrue(math.isfinite(res.severe_posterior_risk))
        self.assertAlmostEqual(sum(res.posterior_by_hypothesis.values()), 1.0, places=10)
        self.assertAlmostEqual(res.severe_posterior_risk, 1.0, places=10)
        self.assertTrue(res.should_trip)

    def test_zero_total_observed_samples_returns_insufficient_sample_safely(self) -> None:
        res = self.svc.detect(
            layer_id="layer_quote_pricing",
            expected_ratios=self.ratios,
            observed_counts={k: 0 for k in self.ratios},
        )
        self.assertEqual(res.total_observed, 0)
        self.assertFalse(res.is_srm)
        self.assertFalse(res.should_trip)
        self.assertEqual(res.risk_level, "INSUFFICIENT_SAMPLE")
        self.assertEqual(res.p_value, 1.0)

    def test_chi_square_survival_accuracy_across_dofs(self) -> None:
        # Known critical values: chi2(df=1, 3.8415) ~= 0.05; chi2(df=2, 5.9915) ~= 0.05; chi2(df=4, 9.4877) ~= 0.05
        self.assertAlmostEqual(self.svc.chi_square_p_value(3.8415, 1), 0.05, places=3)
        self.assertAlmostEqual(self.svc.chi_square_p_value(5.9915, 2), 0.05, places=3)
        self.assertAlmostEqual(self.svc.chi_square_p_value(9.4877, 4), 0.05, places=3)

    def test_negative_counts_and_invalid_ratios_rejected(self) -> None:
        with self.assertRaises(FreightABError):
            self.svc.detect(
                layer_id="layer_quote_pricing",
                expected_ratios=self.ratios,
                observed_counts={"exp_baseline_pricing": -5, "exp_dynamic_surge_bid": 100, "exp_backhaul_discount": 100},
            )
        with self.assertRaises(FreightABError):
            self.svc.detect(
                layer_id="layer_quote_pricing",
                expected_ratios={"only_one": 1.0},
                observed_counts={"only_one": 100},
            )


if __name__ == "__main__":
    unittest.main()
