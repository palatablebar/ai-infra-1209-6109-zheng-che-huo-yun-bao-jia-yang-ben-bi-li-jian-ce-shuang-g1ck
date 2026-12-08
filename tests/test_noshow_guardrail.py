"""单元测试：noshow_guardrail 爽约率护栏、前测 CUPED、Welford 稳健方差与空样本兜底。"""

from __future__ import annotations

import math
import unittest

from freight_bid_ab.noshow_guardrail.contracts import (
    ExposureOutcome,
    GuardrailPolicy,
    PrePeriodRecord,
    TemporalLeakageError,
)
from freight_bid_ab.noshow_guardrail.service import NoshowGuardrailService


class TestNoshowGuardrail(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = NoshowGuardrailService(
            policy=GuardrailPolicy(
                max_noshow_rate_delta=0.015,
                max_noshow_rate_absolute=0.085,
                min_deal_rate_delta=-0.02,
                z_threshold=1.96,
                min_arm_exposures=20,
            )
        )
        self.start_ts = 1765000000
        self.pre_history = [
            PrePeriodRecord(f"DRV-P-{i}", self.start_ts - 10000 + i * 60, 0.02 + i * 0.005, 0.021 + i * 0.0052)
            for i in range(10)
        ]

    def test_welford_variance_avoids_catastrophic_cancellation_on_large_offset(self) -> None:
        base = 1e5
        values = [base + 1e-4, base + 2e-4, base + 3e-4, base + 4e-4, base + 5e-4]
        stats = self.svc.compute_welford_stats(values)
        self.assertEqual(stats.count, 5)
        self.assertAlmostEqual(stats.mean, base + 3e-4, places=7)
        # Sample variance of [1, 2, 3, 4, 5] * 1e-4 is 2.5e-8
        self.assertAlmostEqual(stats.variance, 2.5e-8, places=12)
        self.assertAlmostEqual(stats.std, math.sqrt(2.5e-8), places=10)

    def test_welford_zero_variance_returns_zero_without_division_error(self) -> None:
        constant = [100000.0] * 30
        stats = self.svc.compute_welford_stats(constant)
        self.assertEqual(stats.variance, 0.0)
        self.assertEqual(stats.std, 0.0)

        const_pre = [
            PrePeriodRecord(f"D-{i}", self.start_ts - 100 - i, 0.03, 0.03)
            for i in range(5)
        ]
        cuped = self.svc.fit_cuped(const_pre, self.start_ts, strict_temporal_guard=True)
        self.assertEqual(cuped.theta, 0.0)
        self.assertEqual(cuped.pre_covariate_variance, 0.0)

    def test_cuped_rejects_post_treatment_temporal_leakage_strict_mode(self) -> None:
        leaked = PrePeriodRecord("DRV-LEAK", self.start_ts + 300, 0.90, 0.91, phase="pre")
        with self.assertRaises(TemporalLeakageError) as ctx:
            self.svc.fit_cuped(self.pre_history + [leaked], self.start_ts, strict_temporal_guard=True)
        self.assertEqual(ctx.exception.error_code, "ERR_TEMPORAL_LEAKAGE")

    def test_cuped_excludes_leaked_records_in_quarantine_mode_and_fits_pre_only(self) -> None:
        clean_fit = self.svc.fit_cuped(self.pre_history, self.start_ts, strict_temporal_guard=True)
        leaked = PrePeriodRecord("DRV-LEAK", self.start_ts + 999, 9.9, -9.9, phase="post")
        quarantined_fit = self.svc.fit_cuped(
            self.pre_history + [leaked],
            self.start_ts,
            strict_temporal_guard=False,
        )
        self.assertEqual(quarantined_fit.excluded_leaked_count, 1)
        self.assertEqual(quarantined_fit.valid_pre_count, len(self.pre_history))
        self.assertAlmostEqual(quarantined_fit.theta, clean_fit.theta, places=10)
        self.assertGreater(quarantined_fit.variance_reduction_ratio, 0.95)

    def test_empty_arm_and_zero_positive_deals_return_safe_bounded_metrics(self) -> None:
        zero_deal_samples = [
            ExposureOutcome(f"DRV-Z-{i}", exposed=1, accepted=0, noshow=0, quote_price=100000.001, pre_covariate=0.03)
            for i in range(25)
        ]
        result = self.svc.evaluate(
            layer_id="layer_quote_pricing",
            experiment_id="exp_empty_pos",
            experiment_start_ts=self.start_ts,
            pre_history=self.pre_history,
            control_samples=[],
            treatment_samples=zero_deal_samples,
        )
        self.assertEqual(result.control.sample_status, "EMPTY_ARM")
        self.assertEqual(result.treatment.sample_status, "ZERO_POSITIVE")
        self.assertEqual(result.control.noshow_rate, 0.0)
        self.assertEqual(result.treatment.noshow_rate, 0.0)
        self.assertTrue(math.isfinite(result.z_score))
        self.assertFalse(result.should_trip)

    def test_zero_noshow_positive_arm_stays_healthy_without_nan(self) -> None:
        ctrl = [
            ExposureOutcome(f"C-{i}", exposed=1, accepted=1, noshow=0, quote_price=5000.0, pre_covariate=0.03)
            for i in range(40)
        ]
        trt = [
            ExposureOutcome(f"T-{i}", exposed=1, accepted=1, noshow=0, quote_price=5050.0, pre_covariate=0.03)
            for i in range(40)
        ]
        result = self.svc.evaluate(
            layer_id="layer_quote_pricing",
            experiment_id="exp_clean",
            experiment_start_ts=self.start_ts,
            pre_history=self.pre_history,
            control_samples=ctrl,
            treatment_samples=trt,
        )
        self.assertEqual(result.treatment.sample_status, "ZERO_NOSHOW")
        self.assertEqual(result.z_score, 0.0)
        self.assertFalse(result.should_trip)
        self.assertEqual(result.severity, "HEALTHY")

    def test_noshow_rate_spike_triggers_critical_guardrail_breach(self) -> None:
        ctrl = [
            ExposureOutcome(f"C-{i}", exposed=1, accepted=1 if i < 120 else 0, noshow=1 if i < 4 else 0, quote_price=6000.0, pre_covariate=0.03)
            for i in range(200)
        ]
        trt = [
            ExposureOutcome(f"T-{i}", exposed=1, accepted=1 if i < 125 else 0, noshow=1 if i < 24 else 0, quote_price=6100.0, pre_covariate=0.03)
            for i in range(200)
        ]
        result = self.svc.evaluate(
            layer_id="layer_quote_pricing",
            experiment_id="exp_dynamic_surge_bid",
            experiment_start_ts=self.start_ts,
            pre_history=self.pre_history,
            control_samples=ctrl,
            treatment_samples=trt,
        )
        self.assertTrue(result.should_trip)
        self.assertEqual(result.severity, "CRITICAL")
        self.assertGreater(result.noshow_rate_delta, 0.10)
        self.assertTrue(any("noshow_rate_spike" in r for r in result.breach_reasons))

    def test_deal_rate_drop_breaches_guardrail_even_with_low_noshow(self) -> None:
        ctrl = [
            ExposureOutcome(f"C-{i}", exposed=1, accepted=1 if i < 140 else 0, noshow=1 if i < 3 else 0, quote_price=5200.0, pre_covariate=0.03)
            for i in range(200)
        ]
        trt = [
            ExposureOutcome(f"T-{i}", exposed=1, accepted=1 if i < 100 else 0, noshow=1 if i < 2 else 0, quote_price=5800.0, pre_covariate=0.03)
            for i in range(200)
        ]
        result = self.svc.evaluate(
            layer_id="layer_quote_pricing",
            experiment_id="exp_overpriced",
            experiment_start_ts=self.start_ts,
            pre_history=self.pre_history,
            control_samples=ctrl,
            treatment_samples=trt,
        )
        self.assertTrue(result.should_trip)
        self.assertTrue(any("deal_rate_drop" in r for r in result.breach_reasons))


if __name__ == "__main__":
    unittest.main()
