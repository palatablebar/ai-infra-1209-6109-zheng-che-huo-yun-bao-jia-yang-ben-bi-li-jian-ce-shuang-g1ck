"""单元测试：lane_traffic_hasher 确定性分桶与层间正交性校验。"""

from __future__ import annotations

import unittest

from freight_bid_ab.lane_traffic_hasher.contracts import HashUnit, LayerHashSpec
from freight_bid_ab.lane_traffic_hasher.service import LaneTrafficHasherService


class TestLaneTrafficHasher(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = LaneTrafficHasherService()
        self.spec_pricing = LayerHashSpec(
            layer_id="layer_quote_pricing",
            salt="ftl_quote_pricing_2026_s1",
        )
        self.spec_ranking = LayerHashSpec(
            layer_id="layer_rank_dispatch",
            salt="ftl_rank_dispatch_2026_s2",
        )

    def test_deterministic_bucket_across_repeated_calls(self) -> None:
        unit = HashUnit(driver_id="DRV-8841", lane_id="SH-CD", request_id="REQ-1")
        first = self.svc.hash_for_layer(unit, self.spec_pricing)
        second = self.svc.hash_for_layer(unit, self.spec_pricing)
        self.assertEqual(first.bucket_id, second.bucket_id)
        self.assertEqual(first.hash_prefix, second.hash_prefix)
        self.assertGreaterEqual(first.bucket_id, 0)
        self.assertLess(first.bucket_id, 10_000)

    def test_distinct_layer_salts_yield_orthogonal_buckets(self) -> None:
        units = [
            HashUnit(driver_id=f"DRV-{i:05d}", lane_id=f"LN-{i % 25:02d}")
            for i in range(1200)
        ]
        report = self.svc.verify_orthogonality(
            units=units,
            layer_a=self.spec_pricing,
            layer_b=self.spec_ranking,
            num_bins=10,
            max_cramers_v=0.12,
        )
        self.assertTrue(report.orthogonal)
        self.assertEqual(report.sample_size, 1200)
        self.assertLessEqual(report.cramers_v, 0.12)
        self.assertEqual(report.degrees_of_freedom, 81)

    def test_shared_salt_collision_raises_in_multi_layer_hash(self) -> None:
        unit = HashUnit(driver_id="DRV-9001", lane_id="GZ-WH")
        duplicate_salt_spec = LayerHashSpec(
            layer_id="layer_deposit_nudge",
            salt=self.spec_pricing.salt,
        )
        with self.assertRaises(ValueError):
            self.svc.hash_across_layers(unit, [self.spec_pricing, duplicate_salt_spec])

    def test_unit_scope_driver_vs_driver_lane_separation(self) -> None:
        u1 = HashUnit(driver_id="DRV-777", lane_id="SH-CD")
        u2 = HashUnit(driver_id="DRV-777", lane_id="BJ-XA")
        driver_scope = LayerHashSpec(layer_id="l1", salt="s_drv", unit_scope="driver")
        lane_scope = LayerHashSpec(layer_id="l1", salt="s_drv", unit_scope="driver_lane")

        self.assertEqual(
            self.svc.hash_for_layer(u1, driver_scope).bucket_id,
            self.svc.hash_for_layer(u2, driver_scope).bucket_id,
        )
        self.assertNotEqual(
            self.svc.hash_for_layer(u1, lane_scope).bucket_id,
            self.svc.hash_for_layer(u2, lane_scope).bucket_id,
        )

    def test_uniformity_profile_within_expected_chi_square_bound(self) -> None:
        units = [HashUnit(driver_id=f"DRV-U-{i:05d}", lane_id="SH-GZ") for i in range(2000)]
        profile = self.svc.audit_layer_uniformity(units, self.spec_pricing, num_bins=10)
        self.assertEqual(profile["sample_size"], 2000)
        self.assertEqual(sum(profile["bin_counts"]), 2000)
        self.assertLess(profile["max_relative_deviation"], 0.25)

    def test_orthogonality_flags_identical_layer_salt(self) -> None:
        units = [HashUnit(driver_id=f"DRV-ID-{i:04d}", lane_id="CD-CQ") for i in range(300)]
        report = self.svc.verify_orthogonality(units, self.spec_pricing, self.spec_pricing)
        self.assertFalse(report.orthogonal)
        self.assertIn("identical_layer_and_salt", report.warnings)
        self.assertAlmostEqual(report.cramers_v, 1.0, places=5)

    def test_empty_unit_sample_returns_safe_non_orthogonal_report(self) -> None:
        report = self.svc.verify_orthogonality([], self.spec_pricing, self.spec_ranking)
        self.assertFalse(report.orthogonal)
        self.assertEqual(report.sample_size, 0)
        self.assertIn("empty_unit_sample", report.warnings)


if __name__ == "__main__":
    unittest.main()
