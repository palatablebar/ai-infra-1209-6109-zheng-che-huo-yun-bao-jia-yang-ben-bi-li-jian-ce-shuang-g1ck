"""端到端集成测试：CLI、HTTP dispatch、跨三模块摘要失效传播与只读路径降级回退。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freight_bid_ab.cli import main as cli_main
from freight_bid_ab.server import create_app


class TestEndToEndWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "e2e.sqlite3"
        self.app = create_app(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_http_dispatch_healthz_routes_and_not_found(self) -> None:
        status_h, health = self.app.dispatch("GET", "/healthz")
        self.assertEqual(status_h, 200)
        self.assertEqual(health["status"], "ok")
        self.assertFalse(health["degraded_storage"])
        self.assertEqual(health["active_layers"], 3)

        status_r, routes = self.app.dispatch("GET", "/routes")
        self.assertEqual(status_r, 200)
        self.assertGreaterEqual(len(routes["routes"]), 7)
        self.assertEqual(len(routes["layers"]), 3)

        status_404, missing = self.app.dispatch("GET", "/api/nonexistent")
        self.assertEqual(status_404, 404)
        self.assertEqual(missing["error_code"], "ERR_NOT_FOUND")

    def test_http_dispatch_full_route_guardrail_auto_trip_and_recover_flow(self) -> None:
        status_1, ticket_1 = self.app.dispatch(
            "POST",
            "/api/ab/route",
            {
                "request_id": "E2E-REQ-1",
                "driver_id": "DRV-10294",
                "lane_id": "SH-CD",
                "quote_amount": 6850.0,
            },
        )
        self.assertEqual(status_1, 200)
        self.assertEqual(len(ticket_1["assignments"]), 3)

        start_ts = 1765000000
        pre = [
            {"driver_id": f"P-{i}", "recorded_ts": start_ts - 5000 + i * 30, "pre_noshow_rate": 0.02 + i * 0.004, "pre_outcome": 0.021 + i * 0.004}
            for i in range(8)
        ]
        ctrl = [
            {"driver_id": f"C-{i}", "exposed": 1, "accepted": 1 if i < 60 else 0, "noshow": 1 if i < 2 else 0, "quote_price": 100000.0 + i * 0.001, "pre_covariate": 0.03}
            for i in range(100)
        ]
        trt = [
            {"driver_id": f"T-{i}", "exposed": 1, "accepted": 1 if i < 62 else 0, "noshow": 1 if i < 14 else 0, "quote_price": 100000.0 + i * 0.001, "pre_covariate": 0.03}
            for i in range(100)
        ]
        status_g, guard = self.app.dispatch(
            "POST",
            "/api/ab/guardrail",
            {
                "layer_id": "layer_quote_pricing",
                "experiment_id": "exp_dynamic_surge_bid",
                "experiment_start_ts": start_ts,
                "pre_history": pre,
                "control_samples": ctrl,
                "treatment_samples": trt,
                "expected_ratios": {"exp_baseline_pricing": 0.5, "exp_dynamic_surge_bid": 0.3, "exp_backhaul_discount": 0.2},
                "observed_counts": {"exp_baseline_pricing": 500, "exp_dynamic_surge_bid": 300, "exp_backhaul_discount": 200},
                "auto_trip": True,
            },
        )
        self.assertEqual(status_g, 200)
        self.assertTrue(guard["should_trip"])
        self.assertIn("voucher", guard)
        self.assertEqual(guard["voucher"]["to_state"], "TRIPPED")

        status_2, ticket_2 = self.app.dispatch(
            "POST",
            "/api/ab/route",
            {
                "request_id": "E2E-REQ-2",
                "driver_id": "DRV-10294",
                "lane_id": "SH-CD",
                "quote_amount": 6850.0,
            },
        )
        self.assertEqual(status_2, 200)
        self.assertIn("layer_quote_pricing", ticket_2["fallback_layers"])
        self.assertNotEqual(ticket_1["routing_digest"], ticket_2["routing_digest"])

        status_rec, rec = self.app.dispatch(
            "POST",
            "/api/breaker/recover",
            {
                "layer_id": "layer_quote_pricing",
                "expected_version": guard["voucher"]["new_version"],
                "reason": "e2e_verified",
            },
        )
        self.assertEqual(status_rec, 200)
        self.assertEqual(rec["voucher"]["to_state"], "ACTIVE")

        status_j, journal = self.app.dispatch("GET", "/api/ab/journal?limit=10&kind=all")
        self.assertEqual(status_j, 200)
        self.assertEqual(journal["decision_count"], 2)
        self.assertEqual(journal["voucher_count"], 2)

    def test_http_dispatch_stale_version_returns_409_conflict(self) -> None:
        s1, _ = self.app.dispatch(
            "POST",
            "/api/breaker/trip",
            {
                "layer_id": "layer_deposit_nudge",
                "expected_version": 1,
                "reason": "manual_check",
            },
        )
        self.assertEqual(s1, 200)
        s2, err = self.app.dispatch(
            "POST",
            "/api/breaker/trip",
            {
                "layer_id": "layer_deposit_nudge",
                "expected_version": 1,
                "reason": "stale_client",
            },
        )
        self.assertEqual(s2, 409)
        self.assertEqual(err["error_code"], "ERR_VERSION_CONFLICT")

    def test_cross_three_module_digest_propagation_invalidates_all_caches(self) -> None:
        self.app.dispatch(
            "POST",
            "/api/ab/route",
            {
                "request_id": "PROP-1",
                "driver_id": "DRV-5555",
                "lane_id": "GZ-WH",
                "quote_amount": 4900.0,
            },
        )
        self.app.dispatch("GET", "/api/ab/journal?limit=5")
        self.assertTrue(self.app.router.has_cached_topology)
        self.assertEqual(len(self.app.allocator.cached_layer_ids), 3)
        self.assertGreater(self.app.journal.cached_view_count, 0)

        status, resp = self.app.dispatch(
            "POST",
            "/api/breaker/trip",
            {
                "layer_id": "layer_rank_dispatch",
                "expected_version": 1,
                "reason": "propagation_test",
            },
        )
        self.assertEqual(status, 200)
        new_digest = resp["voucher"]["routing_digest"]
        self.assertEqual(
            set(resp["invalidation"]["invalidated_modules"]),
            {"ortho_layer_router", "mutex_slot_alloc", "experiment_journal"},
        )
        self.assertEqual(self.app.router.cached_digest, new_digest)
        self.assertEqual(self.app.allocator.cached_digest, new_digest)
        self.assertEqual(self.app.journal.cached_digest, new_digest)
        self.assertFalse(self.app.router.has_cached_topology)
        self.assertEqual(self.app.allocator.cached_layer_ids, [])

    def test_readonly_blocker_file_triggers_automatic_tempdir_fallback(self) -> None:
        blocker = Path(self.tmp.name) / "blocked_parent_file"
        blocker.write_text("blocker_not_a_directory", encoding="utf-8")
        degraded_app = create_app(db_path=blocker / "freight.sqlite3")
        status, health = degraded_app.dispatch("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertTrue(health["degraded_storage"])
        self.assertIsNotNone(health["fallback_reason"])
        s_route, ticket = degraded_app.dispatch(
            "POST",
            "/api/ab/route",
            {
                "request_id": "DEG-1",
                "driver_id": "DRV-9090",
                "lane_id": "SZ-NJ",
                "quote_amount": 5500.0,
            },
        )
        self.assertEqual(s_route, 200)
        self.assertEqual(len(ticket["assignments"]), 3)

    def test_cli_demo_exits_zero_with_valid_json_report(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo", "--db", str(Path(self.tmp.name) / "cli_demo.sqlite3")])
        self.assertEqual(code, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["mode"], "demo")
        self.assertNotEqual(report["initial_digest"], report["tripped_digest"])
        self.assertTrue(report["guardrail_auto_trip"]["should_trip"])
        self.assertIn("layer_quote_pricing", report["ticket_after_trip"]["fallback_layers"])

    def test_cli_degraded_exits_zero_and_exercises_all_guards(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["mode"], "degraded")
        self.assertTrue(report["degraded_storage"])
        self.assertEqual(report["cycle_detection"]["error_code"], "ERR_CYCLIC_DEPENDENCY")
        self.assertTrue(report["extreme_srm"]["should_trip"])
        self.assertEqual(report["temporal_leakage_guard"]["error_code"], "ERR_TEMPORAL_LEAKAGE")


if __name__ == "__main__":
    unittest.main()
