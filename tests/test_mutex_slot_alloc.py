"""单元测试：mutex_slot_alloc 最大余额法 10,000 桶守恒分配器。"""

from __future__ import annotations

import unittest

from freight_bid_ab.mutex_slot_alloc.contracts import (
    TOTAL_BUCKETS,
    ExperimentWeight,
    SlotConservationError,
)
from freight_bid_ab.mutex_slot_alloc.service import MutexSlotAllocatorService


class TestMutexSlotAlloc(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = MutexSlotAllocatorService(total_buckets=TOTAL_BUCKETS)

    def test_largest_remainder_conserves_exact_10000_buckets_for_repeating_thirds(self) -> None:
        weights = [
            ExperimentWeight("exp_a", "var_a", 1.0),
            ExperimentWeight("exp_b", "var_b", 1.0),
            ExperimentWeight("exp_c", "var_c", 1.0),
        ]
        plan = self.svc.build_plan("dom_assurance", "layer_deposit_nudge", weights, "dig_v1")
        self.assertEqual(plan.allocated_total, 10_000)
        counts = [slot.bucket_count for slot in plan.slots]
        self.assertEqual(sorted(counts), [3333, 3333, 3334])
        invariants = self.svc.audit_plan(plan)
        self.assertTrue(invariants["conserved"])
        self.assertTrue(invariants["non_overlapping"])

    def test_largest_remainder_conserves_total_for_prime_seven_way_split(self) -> None:
        weights = [
            ExperimentWeight(f"exp_{i}", f"var_{i}", float(i + 1))
            for i in range(7)
        ]
        plan = self.svc.build_plan("dom_seven", "layer_seven", weights, "dig_seven")
        self.assertEqual(sum(s.bucket_count for s in plan.slots), 10_000)
        self.assertEqual(plan.slots[0].start_bucket, 0)
        self.assertEqual(plan.slots[-1].end_bucket, 10_000)

    def test_contiguous_non_overlapping_intervals_cover_full_space(self) -> None:
        weights = [
            ExperimentWeight("exp_ctl", "base", 0.50),
            ExperimentWeight("exp_surge", "surge", 0.30),
            ExperimentWeight("exp_backhaul", "backhaul", 0.20),
        ]
        plan = self.svc.build_plan("dom_pricing", "layer_quote_pricing", weights, "dig_1")
        covered: set[int] = set()
        for slot in plan.slots:
            for b in range(slot.start_bucket, slot.end_bucket):
                self.assertNotIn(b, covered)
                covered.add(b)
        self.assertEqual(len(covered), 10_000)
        self.assertEqual(min(covered), 0)
        self.assertEqual(max(covered), 9_999)

    def test_locate_slot_for_every_boundary_bucket(self) -> None:
        weights = [
            ExperimentWeight("exp_1", "v1", 0.50),
            ExperimentWeight("exp_2", "v2", 0.30),
            ExperimentWeight("exp_3", "v3", 0.20),
        ]
        plan = self.svc.build_plan("dom_b", "layer_b", weights, "dig_b")
        self.assertEqual(self.svc.resolve_bucket(plan, 0).experiment_id, "exp_1")
        self.assertEqual(self.svc.resolve_bucket(plan, 4999).experiment_id, "exp_1")
        self.assertEqual(self.svc.resolve_bucket(plan, 5000).experiment_id, "exp_2")
        self.assertEqual(self.svc.resolve_bucket(plan, 7999).experiment_id, "exp_2")
        self.assertEqual(self.svc.resolve_bucket(plan, 8000).experiment_id, "exp_3")
        self.assertEqual(self.svc.resolve_bucket(plan, 9999).experiment_id, "exp_3")
        with self.assertRaises(SlotConservationError):
            self.svc.resolve_bucket(plan, 10_000)

    def test_rejects_negative_zero_sum_and_duplicate_weights(self) -> None:
        with self.assertRaises(SlotConservationError):
            ExperimentWeight("exp_neg", "v", -0.1)
        with self.assertRaises(SlotConservationError):
            self.svc.build_plan(
                "dom_zero",
                "layer_zero",
                [ExperimentWeight("e1", "v1", 0.0), ExperimentWeight("e2", "v2", 0.0)],
            )
        with self.assertRaises(SlotConservationError):
            self.svc.build_plan(
                "dom_dup",
                "layer_dup",
                [ExperimentWeight("same", "v1", 0.5), ExperimentWeight("same", "v2", 0.5)],
            )

    def test_cache_invalidates_when_routing_digest_changes(self) -> None:
        weights = [ExperimentWeight("e1", "v1", 0.5), ExperimentWeight("e2", "v2", 0.5)]
        plan1 = self.svc.get_or_build_plan("dom_c", "layer_c", weights, routing_digest="dig_A")
        self.assertIn("layer_c", self.svc.cached_layer_ids)
        self.assertEqual(plan1.routing_digest, "dig_A")

        changed = self.svc.invalidate_on_digest_change("dig_B")
        self.assertTrue(changed)
        self.assertEqual(self.svc.cached_layer_ids, [])
        self.assertEqual(self.svc.cached_digest, "dig_B")
        self.assertGreaterEqual(self.svc.invalidation_count, 2)

    def test_deterministic_tie_breaking_by_experiment_id(self) -> None:
        weights_order_1 = [
            ExperimentWeight("exp_z", "vz", 1.0),
            ExperimentWeight("exp_a", "va", 1.0),
            ExperimentWeight("exp_m", "vm", 1.0),
        ]
        weights_order_2 = list(reversed(weights_order_1))
        plan_1 = self.svc.build_plan("d", "l1", weights_order_1, "dig_t1")
        plan_2 = self.svc.build_plan("d", "l2", weights_order_2, "dig_t1")
        counts_1 = {s.experiment_id: s.bucket_count for s in plan_1.slots}
        counts_2 = {s.experiment_id: s.bucket_count for s in plan_2.slots}
        self.assertEqual(counts_1, counts_2)
        self.assertEqual(counts_1["exp_a"], 3334)


if __name__ == "__main__":
    unittest.main()
