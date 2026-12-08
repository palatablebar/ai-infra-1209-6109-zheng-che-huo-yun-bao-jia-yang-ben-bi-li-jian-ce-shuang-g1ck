"""单元测试：breaker_state_ctl SQLite WAL 乐观锁熔断状态机与跨模块摘要广播。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freight_bid_ab.breaker_state_ctl.contracts import RecoverCommand, TripCommand
from freight_bid_ab.breaker_state_ctl.service import BreakerStateControlService
from freight_bid_ab.core.ab_wal_store import (
    ABWalStore,
    InvalidTransitionError,
    StaleVersionError,
)
from freight_bid_ab.experiment_journal.service import ExperimentJournalService
from freight_bid_ab.lane_traffic_hasher.service import LaneTrafficHasherService
from freight_bid_ab.mutex_slot_alloc.service import MutexSlotAllocatorService
from freight_bid_ab.noshow_guardrail.contracts import ExposureOutcome, GuardrailPolicy, PrePeriodRecord
from freight_bid_ab.noshow_guardrail.service import NoshowGuardrailService
from freight_bid_ab.ortho_layer_router.contracts import RouteRequest
from freight_bid_ab.ortho_layer_router.service import OrthoLayerRouterService
from freight_bid_ab.srm_chi_detector.service import SRMChiDetectorService


class TestBreakerStateCtl(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "breaker.sqlite3"
        self.store = ABWalStore(self.db_path)
        self.store.seed_layers_if_empty(
            [
                {
                    "layer_id": "layer_quote_pricing",
                    "domain_id": "dom_ftl_pricing",
                    "salt": "salt_quote_1",
                    "baseline_variant": "baseline_v0",
                    "experiments": [
                        {"experiment_id": "exp_base", "variant": "baseline_v0", "weight": 0.5, "prerequisites": []},
                        {"experiment_id": "exp_surge", "variant": "surge_v2", "weight": 0.5, "prerequisites": []},
                    ],
                }
            ]
        )
        self.hasher = LaneTrafficHasherService()
        self.allocator = MutexSlotAllocatorService()
        self.router = OrthoLayerRouterService(hasher=self.hasher, allocator=self.allocator)
        self.journal = ExperimentJournalService(store=self.store)
        self.breaker = BreakerStateControlService(
            store=self.store,
            router_service=self.router,
            allocator_service=self.allocator,
            journal_service=self.journal,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_wal_optimistic_lock_rejects_stale_version_on_trip(self) -> None:
        voucher, _ = self.breaker.trip_layer(
            TripCommand("layer_quote_pricing", expected_version=1, reason="noshow_spike")
        )
        self.assertEqual(voucher.new_version, 2)
        with self.assertRaises(StaleVersionError) as ctx:
            self.breaker.trip_layer(
                TripCommand("layer_quote_pricing", expected_version=1, reason="stale_retry")
            )
        self.assertEqual(ctx.exception.error_code, "ERR_VERSION_CONFLICT")

    def test_trip_and_recover_lifecycle_increments_version_and_rotates_digest(self) -> None:
        d0 = self.store.get_routing_digest()
        trip_voucher, _ = self.breaker.trip_layer(
            TripCommand("layer_quote_pricing", expected_version=1, reason="spike")
        )
        d1 = trip_voucher.routing_digest
        self.assertNotEqual(d0, d1)
        self.assertEqual(trip_voucher.to_state, "TRIPPED")
        self.assertEqual(trip_voucher.new_version, 2)

        rec_voucher, _ = self.breaker.recover_layer(
            RecoverCommand("layer_quote_pricing", expected_version=2, reason="fixed")
        )
        d2 = rec_voucher.routing_digest
        self.assertNotEqual(d1, d2)
        self.assertEqual(rec_voucher.to_state, "ACTIVE")
        self.assertEqual(rec_voucher.new_version, 3)

    def test_invalid_transition_double_trip_or_active_recover_rejected(self) -> None:
        with self.assertRaises(InvalidTransitionError):
            self.breaker.recover_layer(
                RecoverCommand("layer_quote_pricing", expected_version=1, reason="already_active")
            )
        self.breaker.trip_layer(
            TripCommand("layer_quote_pricing", expected_version=1, reason="first_trip")
        )
        with self.assertRaises(InvalidTransitionError):
            self.breaker.trip_layer(
                TripCommand("layer_quote_pricing", expected_version=2, reason="double_trip")
            )

    def test_trip_broadcasts_digest_invalidation_to_three_downstream_modules(self) -> None:
        init_digest = self.store.get_routing_digest()
        req = RouteRequest("REQ-W1", "DRV-991", "SH-CD", 6000.0)
        self.router.route(req, self.store.list_layers(), init_digest)
        self.journal.query_journal(limit=5)
        self.assertTrue(self.router.has_cached_topology)
        self.assertIn("layer_quote_pricing", self.allocator.cached_layer_ids)
        self.assertGreater(self.journal.cached_view_count, 0)

        voucher, broadcast = self.breaker.trip_layer(
            TripCommand("layer_quote_pricing", expected_version=1, reason="noshow_spike")
        )
        self.assertEqual(
            set(broadcast.invalidated_modules),
            {"ortho_layer_router", "mutex_slot_alloc", "experiment_journal"},
        )
        self.assertFalse(self.router.has_cached_topology)
        self.assertEqual(self.allocator.cached_layer_ids, [])
        self.assertEqual(self.router.cached_digest, voucher.routing_digest)
        self.assertEqual(self.allocator.cached_digest, voucher.routing_digest)
        self.assertEqual(self.journal.cached_digest, voucher.routing_digest)

    def test_recover_broadcasts_digest_invalidation_and_restores_experiment_routing(self) -> None:
        self.breaker.trip_layer(
            TripCommand("layer_quote_pricing", expected_version=1, reason="spike")
        )
        req = RouteRequest("REQ-R1", "DRV-992", "SH-CD", 6000.0)
        tripped_ticket = self.router.route(req, self.store.list_layers(), self.store.get_routing_digest())
        self.assertTrue(tripped_ticket.assignments[0].fallback_applied)

        rec_voucher, broadcast = self.breaker.recover_layer(
            RecoverCommand("layer_quote_pricing", expected_version=2, reason="verified")
        )
        self.assertEqual(len(broadcast.invalidated_modules), 3)
        recovered_ticket = self.router.route(req, self.store.list_layers(), rec_voucher.routing_digest)
        self.assertFalse(recovered_ticket.assignments[0].fallback_applied)

    def test_auto_trip_triggered_by_noshow_guardrail_or_severe_srm(self) -> None:
        guardrail_svc = NoshowGuardrailService(GuardrailPolicy(min_arm_exposures=20))
        srm_svc = SRMChiDetectorService()
        start_ts = 1765000000
        pre = [PrePeriodRecord(f"P-{i}", start_ts - 5000 + i * 30, 0.02 + i * 0.002, 0.02 + i * 0.002) for i in range(6)]
        ctrl = [ExposureOutcome(f"C-{i}", 1, 1, 1 if i < 2 else 0, 5000.0, 0.03) for i in range(80)]
        trt = [ExposureOutcome(f"T-{i}", 1, 1, 1 if i < 16 else 0, 5000.0, 0.03) for i in range(80)]
        g_eval = guardrail_svc.evaluate("layer_quote_pricing", "exp_surge", start_ts, pre, ctrl, trt)
        s_eval = srm_svc.detect(
            "layer_quote_pricing",
            {"exp_base": 0.5, "exp_surge": 0.5},
            {"exp_base": 6200, "exp_surge": 3800},
        )
        decision, voucher, broadcast = self.breaker.evaluate_and_maybe_trip(
            layer_id="layer_quote_pricing",
            guardrail=g_eval,
            srm=s_eval,
        )
        self.assertTrue(decision.should_trip)
        self.assertIsNotNone(voucher)
        self.assertIsNotNone(broadcast)
        self.assertEqual(self.breaker.get_status("layer_quote_pricing").state, "TRIPPED")

    def test_weight_rebalance_under_optimistic_lock_rotates_digest(self) -> None:
        old_digest = self.store.get_routing_digest()
        updated, broadcast = self.breaker.update_layer_weights(
            layer_id="layer_quote_pricing",
            expected_version=1,
            experiments=[
                {"experiment_id": "exp_base", "variant": "baseline_v0", "weight": 0.8, "prerequisites": []},
                {"experiment_id": "exp_surge", "variant": "surge_v2", "weight": 0.2, "prerequisites": []},
            ],
        )
        self.assertEqual(updated["new_version"], 2)
        self.assertNotEqual(updated["routing_digest"], old_digest)
        self.assertIn("mutex_slot_alloc", broadcast.invalidated_modules)


if __name__ == "__main__":
    unittest.main()
