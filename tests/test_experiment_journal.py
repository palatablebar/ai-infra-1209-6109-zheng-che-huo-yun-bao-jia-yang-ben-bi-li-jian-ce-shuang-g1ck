"""单元测试：experiment_journal 路由裁决单、熔断回切凭证与原子 JSON 落盘。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freight_bid_ab.core.ab_wal_store import ABWalStore, utc_now_iso
from freight_bid_ab.experiment_journal.service import ExperimentJournalService
from freight_bid_ab.noshow_guardrail.contracts import ExposureOutcome, GuardrailPolicy, PrePeriodRecord
from freight_bid_ab.noshow_guardrail.service import NoshowGuardrailService
from freight_bid_ab.ortho_layer_router.contracts import LayerAssignment, RoutingDecisionTicket
from freight_bid_ab.srm_chi_detector.service import SRMChiDetectorService


class TestExperimentJournal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "journal.sqlite3"
        self.store = ABWalStore(self.db_path)
        self.store.seed_layers_if_empty(
            [
                {
                    "layer_id": "layer_quote_pricing",
                    "domain_id": "dom_pricing",
                    "salt": "s1",
                    "baseline_variant": "base_v0",
                    "experiments": [
                        {"experiment_id": "exp_base", "variant": "base_v0", "weight": 1.0, "prerequisites": []}
                    ],
                }
            ]
        )
        self.journal = ExperimentJournalService(self.store)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _sample_ticket(self, req_id: str, digest: str) -> RoutingDecisionTicket:
        return RoutingDecisionTicket(
            ticket_id=f"TKT-{req_id}",
            request_id=req_id,
            driver_id="DRV-1101",
            lane_id="SH-CD",
            quote_amount=5800.0,
            routing_digest=digest,
            assignments=(
                LayerAssignment(
                    layer_id="layer_quote_pricing",
                    domain_id="dom_pricing",
                    layer_version=1,
                    layer_state="ACTIVE",
                    bucket_id=1234,
                    matched_experiment_id="exp_base",
                    assigned_experiment_id="exp_base",
                    assigned_variant="base_v0",
                    fallback_applied=False,
                ),
            ),
            fallback_layers=(),
            created_at=utc_now_iso(),
        )

    def test_record_and_query_decision_tickets_bound_to_routing_digest(self) -> None:
        digest = self.store.get_routing_digest()
        self.journal.record_decision(self._sample_ticket("R1", digest))
        self.journal.record_decision(self._sample_ticket("R2", digest))
        snap = self.journal.query_journal(limit=10, kind="decision")
        self.assertEqual(snap.decision_count, 2)
        self.assertEqual(snap.voucher_count, 0)
        self.assertTrue(all(item["routing_digest"] == digest for item in snap.decisions))

    def test_create_voucher_embeds_guardrail_and_srm_trigger_evidence(self) -> None:
        g_svc = NoshowGuardrailService(GuardrailPolicy(min_arm_exposures=10))
        s_svc = SRMChiDetectorService()
        start_ts = 1765000000
        pre = [PrePeriodRecord(f"P{i}", start_ts - 2000 + i * 20, 0.02 + i * 0.003, 0.02 + i * 0.003) for i in range(5)]
        ctrl = [ExposureOutcome(f"C{i}", 1, 1, 0, 5000.0, 0.03) for i in range(30)]
        trt = [ExposureOutcome(f"T{i}", 1, 1, 1 if i < 6 else 0, 5000.0, 0.03) for i in range(30)]
        g_eval = g_svc.evaluate("layer_quote_pricing", "exp_surge", start_ts, pre, ctrl, trt)
        s_eval = s_svc.detect("layer_quote_pricing", {"a": 0.5, "b": 0.5}, {"a": 400, "b": 100})

        voucher = self.journal.create_and_record_voucher(
            layer_id="layer_quote_pricing",
            action="TRIP",
            from_state="ACTIVE",
            to_state="TRIPPED",
            previous_version=1,
            new_version=2,
            routing_digest="dig_new_v2",
            reason="noshow_and_srm_breach",
            actor="unit_test",
            invalidated_modules=("ortho_layer_router", "mutex_slot_alloc", "experiment_journal"),
            guardrail=g_eval,
            srm=s_eval,
        )
        self.assertIn("guardrail", voucher.trigger_metrics)
        self.assertIn("srm", voucher.trigger_metrics)
        snap = self.journal.query_journal(limit=5, kind="voucher")
        self.assertEqual(snap.voucher_count, 1)
        self.assertEqual(snap.vouchers[0]["voucher_id"], voucher.voucher_id)

    def test_journal_view_cache_invalidates_on_digest_change(self) -> None:
        self.journal.query_journal(limit=5, kind="all")
        self.assertEqual(self.journal.cached_view_count, 1)
        changed = self.journal.invalidate_on_digest_change("new_digest_xyz")
        self.assertTrue(changed)
        self.assertEqual(self.journal.cached_view_count, 0)
        self.assertEqual(self.journal.cached_digest, "new_digest_xyz")

    def test_atomic_json_snapshot_export_creates_valid_json_without_tmp_leftover(self) -> None:
        digest = self.store.get_routing_digest()
        self.journal.record_decision(self._sample_ticket("R-EXP", digest))
        out_path = Path(self.tmp.name) / "exports" / "snapshot.json"
        written = self.journal.export_snapshot(out_path)
        self.assertTrue(written.is_file())
        parsed = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(parsed["routing_digest"], digest)
        self.assertEqual(parsed["decision_count"], 1)
        tmp_leftovers = list(out_path.parent.glob("*.tmp"))
        self.assertEqual(tmp_leftovers, [])

    def test_digest_filter_separates_pre_trip_and_post_trip_entries(self) -> None:
        self.journal.record_decision(self._sample_ticket("PRE", "dig_pre"))
        self.journal.record_decision(self._sample_ticket("POST", "dig_post"))
        only_post = self.journal.query_journal(limit=10, kind="decision", digest_filter="dig_post")
        self.assertEqual(only_post.decision_count, 1)
        self.assertEqual(only_post.decisions[0]["request_id"], "POST")

    def test_query_validation_rejects_invalid_kind_and_limit(self) -> None:
        with self.assertRaises(ValueError):
            self.journal.query_journal(limit=0, kind="all")
        with self.assertRaises(ValueError):
            self.journal.query_journal(limit=10, kind="unknown_kind")


if __name__ == "__main__":
    unittest.main()
