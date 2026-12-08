"""Agent 回归测试：报价护栏回放的五项硬要求。

覆盖：
1. 历史赔付分整体抬高后，CUPED 校准与回切结论不漂移；
2. 极端分值/边界比例下精确算术不漏判样本比例异常；
3. 十万条报价流式回放额外峰值内存 <= 8 MiB；
4. 偏远新线偶发爽约不立即回切，持续异常由护栏按窗口确认后回切；
5. 并发切版时回切凭证与实际生效版本/摘要强一致。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import tracemalloc
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from freight_bid_ab.cli import main as cli_main
from freight_bid_ab.guardrail_replay import (
    ConcurrentRollbackCoordinator,
    ExactRatio,
    ExactWeightedRatioAccumulator,
    ReplayTimingPolicy,
    exact_sample_ratio_anomaly,
    ratio_delta_exceeds,
    ratio_meets_threshold,
    replay_quotes,
    verify_voucher_binding,
)
from freight_bid_ab.guardrail_replay.calibration import fit_shift_invariant_cuped
from freight_bid_ab.noshow_guardrail.contracts import (
    ExposureOutcome,
    GuardrailPolicy,
    PrePeriodRecord,
)
from freight_bid_ab.noshow_guardrail.service import NoshowGuardrailService
from freight_bid_ab.server import create_app

MI_B = 1024 * 1024


def moderate_stream(
    lane: str,
    bad_windows: set[int],
    *,
    n_windows: int = 4,
    per_window: int = 400,
    treatment_noshows: int = 8,
    control_noshows: int = 1,
    score_base: int = 100_000,
    score_shift: int = 0,
    remote: bool = False,
) -> list[dict]:
    records: list[dict] = []
    for w in range(n_windows):
        bad = w in bad_windows
        for j in range(per_window):
            arm = "control" if j % 2 == 0 else "treatment"
            idx = w * per_window + j
            noshow = 0
            if arm == "treatment" and bad and (j // 2) < treatment_noshows:
                noshow = 1
            if arm == "control" and (j // 2) < control_noshows:
                noshow = 1
            rec = {
                "quote_id": f"Q-{lane}-{idx}",
                "lane_id": lane,
                "arm": arm,
                "window_index": w,
                "exposed": 1,
                "accepted": 1,
                "noshow": noshow,
                "payout_score": score_base + score_shift + idx,
            }
            if remote:
                rec["is_remote_new"] = True
            records.append(rec)
    return records


def shifted_pre_history(score_base: int, shift: int, count: int = 12) -> list[dict]:
    return [
        {
            "driver_id": f"P-{i}",
            "recorded_ts": 1_765_000_000 - 10_000 + i * 60,
            "phase": "pre",
            "payout_score": score_base + shift + i * 10,
            "pre_outcome": 0.02 + i * 0.001,
        }
        for i in range(count)
    ]


class TestExactRatioUnderExtremeScores(unittest.TestCase):
    def test_boundary_comparison_uses_integer_cross_multiplication(self) -> None:
        # 17/200 恰为十进制阈值 0.085；16/200 低于阈值
        self.assertTrue(ratio_meets_threshold(17, 200, "0.085"))
        self.assertFalse(ratio_meets_threshold(16, 200, "0.085"))
        self.assertTrue(ratio_meets_threshold(100, 1000, 0.1))
        self.assertFalse(ratio_meets_threshold(99, 1000, 0.1))

    def test_delta_exact(self) -> None:
        self.assertTrue(ratio_delta_exceeds(24, 125, 4, 120, 0.015))
        self.assertFalse(ratio_delta_exceeds(5, 200, 4, 200, 0.015))

    def test_exact_ratio_ordering(self) -> None:
        self.assertGreater(ExactRatio.from_counts(1, 3), ExactRatio.from_value("0.3"))
        self.assertEqual(ExactRatio.from_counts(2, 4), ExactRatio.from_value("0.5"))
        self.assertEqual(ExactRatio.from_counts(17, 200).compare("0.085"), 0)

    def test_srm_ratio_anomaly_exact(self) -> None:
        dirty = exact_sample_ratio_anomaly(
            {"a": 6120, "b": 1840, "c": 2040},
            {"a": 0.5, "b": 0.3, "c": 0.2},
            max_relative_drift="0.10",
        )
        self.assertTrue(dirty["is_anomaly"])
        balanced = exact_sample_ratio_anomaly(
            {"a": 5000, "b": 3000, "c": 2000},
            {"a": 0.5, "b": 0.3, "c": 0.2},
            max_relative_drift="0.10",
        )
        self.assertFalse(balanced["is_anomaly"])

    def test_weighted_ratio_exact_at_1e18_where_float_collapses(self) -> None:
        w = 10**18
        acc = ExactWeightedRatioAccumulator()
        acc.add(w + 1, 1)
        acc.add(w + 3, 0)
        self.assertEqual(acc.ratio.numerator, w + 1)
        self.assertEqual(acc.ratio.denominator, 2 * w + 4)
        # 浮点在该量级无法区分 +1/+3 扰动
        self.assertEqual(float(w + 1), float(w + 3))
        # 十万条极端分值流式累积仍精确且 O(1) 状态
        big = ExactWeightedRatioAccumulator()
        for i in range(100_000):
            big.add(w + (i % 7), 1 if i < 8500 else 0)
        self.assertEqual(big.count, 100_000)
        self.assertGreater(big.ratio, 0)


class TestShiftInvariance(unittest.TestCase):
    def test_replay_decision_and_calibration_invariant_to_score_elevation(self) -> None:
        policy = ReplayTimingPolicy(
            window_size=400, consecutive_breach_windows=2, remote_grace_windows=1
        )
        base = replay_quotes(
            moderate_stream("LANE-INV", {1, 2}),
            pre_history=shifted_pre_history(100_000, 0),
            policy=policy,
            experiment_start_ts=1_765_000_000,
        )
        shifted = replay_quotes(
            moderate_stream("LANE-INV", {1, 2}, score_shift=10**12),
            pre_history=shifted_pre_history(100_000, 10**12),
            policy=policy,
            experiment_start_ts=1_765_000_000,
            score_shift_applied=10**12,
        )
        self.assertTrue(base.should_rollback)
        self.assertTrue(shifted.should_rollback)
        self.assertEqual(base.first_rollback_window, shifted.first_rollback_window, 2)
        self.assertEqual(
            [w.action for w in base.windows], [w.action for w in shifted.windows]
        )
        self.assertEqual(
            [(d.window_index, d.action) for d in base.rollback_decisions],
            [(d.window_index, d.action) for d in shifted.rollback_decisions],
        )
        self.assertAlmostEqual(
            float(base.calibration["theta"]), float(shifted.calibration["theta"]), places=9
        )
        for w0, w1 in zip(base.windows, shifted.windows):
            self.assertAlmostEqual(w0.cuped_delta, w1.cuped_delta, places=8)

    def test_sparse_healthy_stream_stays_no_rollback_under_extreme_shift(self) -> None:
        policy = ReplayTimingPolicy(window_size=1000)
        sparse = [
            {
                "quote_id": f"S{i}", "lane_id": "LANE-REMOTE-XJ",
                "arm": "control" if i % 2 == 0 else "treatment",
                "exposed": 1, "accepted": 1,
                "noshow": 1 if i in (37, 412, 1500, 2700) else 0,
                "payout_score": 5000 + i,
            }
            for i in range(3000)
        ]
        r0 = replay_quotes(sparse, policy=policy)
        shifted_records = [dict(r, payout_score=r["payout_score"] + 10**15) for r in sparse]
        r1 = replay_quotes(shifted_records, policy=policy, score_shift_applied=10**15)
        self.assertFalse(r0.should_rollback)
        self.assertFalse(r1.should_rollback)
        self.assertEqual([w.action for w in r0.windows], [w.action for w in r1.windows])

    def test_anchor_calibration_math_is_shift_invariant(self) -> None:
        hist = [(1000 + i * 2, 0.02 + i * 0.001) for i in range(20)]
        c0 = fit_shift_invariant_cuped(hist)
        c1 = fit_shift_invariant_cuped([(x + 10**12, y) for x, y in hist])
        self.assertAlmostEqual(c0.theta, c1.theta, places=12)
        self.assertAlmostEqual(c0.variance_x, c1.variance_x, places=6)
        # 中心化差值在极端偏移下仍保留小尺度差异
        self.assertAlmostEqual(c1.adjust_covariate(10**12 + 1000 + 10), c0.adjust_covariate(1010), places=9)

    def test_legacy_guardrail_service_rollback_conclusion_stable_under_shift(self) -> None:
        svc = NoshowGuardrailService(GuardrailPolicy(min_arm_exposures=20))
        start = 1_765_000_000

        def evaluate(shift: int):
            pre = [
                PrePeriodRecord(f"P-{i}", start - 10_000 + i * 60,
                                0.02 + i * 0.005 + shift, 0.021 + i * 0.0052 + shift)
                for i in range(10)
            ]
            ctrl = [
                ExposureOutcome(f"C-{i}", 1, 1 if i < 120 else 0, 1 if i < 4 else 0,
                                6000.0, 0.03 + shift)
                for i in range(200)
            ]
            trt = [
                ExposureOutcome(f"T-{i}", 1, 1 if i < 125 else 0, 1 if i < 24 else 0,
                                6100.0, 0.03 + shift)
                for i in range(200)
            ]
            return svc.evaluate("layer_quote_pricing", "exp_surge", start, pre, ctrl, trt)

        r0 = evaluate(0)
        r9 = evaluate(10**9)
        self.assertTrue(r0.should_trip)
        self.assertTrue(r9.should_trip)
        self.assertEqual(r0.severity, r9.severity)
        self.assertAlmostEqual(r0.z_score, r9.z_score, places=6)
        self.assertAlmostEqual(r0.cuped_noshow_delta, r9.cuped_noshow_delta, places=6)


class TestMemoryBudget100k(unittest.TestCase):
    def test_100k_stream_extra_peak_below_8mib(self) -> None:
        lanes = [f"LANE-MEM-{i:02d}" for i in range(12)]

        def stream():
            for i in range(100_000):
                yield {
                    "quote_id": f"M{i}",
                    "lane_id": lanes[i % len(lanes)],
                    "arm": "control" if i % 2 == 0 else "treatment",
                    "exposed": 1,
                    "accepted": 1,
                    "noshow": 1 if i % 997 == 0 else 0,
                    "payout_score": 10**12 + i,
                    "pre_covariate": 0.03,
                }

        tracemalloc.stop()
        tracemalloc.start(2)
        try:
            report = replay_quotes(stream(), policy=ReplayTimingPolicy(window_size=1000))
            _current, peak = tracemalloc.get_traced_memory()
            if hasattr(tracemalloc, "reset_peak"):
                tracemalloc.reset_peak()
        finally:
            tracemalloc.stop()

        self.assertEqual(report.total_records, 100_000)
        self.assertLessEqual(peak, 8 * MI_B, f"peak {peak/ MI_B:.2f} MiB exceeds 8 MiB")


class TestRollbackTimingDecision(unittest.TestCase):
    def test_sparse_isolated_noshows_on_remote_lane_never_rolls_back(self) -> None:
        policy = ReplayTimingPolicy(window_size=1000)
        stream = [
            {
                "quote_id": f"R{i}", "lane_id": "LANE-REMOTE-XJ",
                "arm": "treatment" if i % 2 else "control",
                "exposed": 1, "accepted": 1,
                "noshow": 1 if i in (37, 412, 1500, 2700) else 0,
                "payout_score": 5000 + (i % 7), "is_remote_new": True,
            }
            for i in range(3000)
        ]
        report = replay_quotes(stream, policy=policy)
        self.assertFalse(report.should_rollback)
        self.assertEqual(report.final_action, "CONTINUE")
        state = report.lane_states[0]
        self.assertEqual(state.phase, "TRIAL")
        self.assertGreaterEqual(state.isolated_noshow_events, 4)

    def test_normal_lane_rolls_back_on_second_consecutive_breach_window(self) -> None:
        policy = ReplayTimingPolicy(window_size=400, consecutive_breach_windows=2)
        report = replay_quotes(moderate_stream("LANE-SH-CD", {1, 2}), policy=policy)
        actions = [w.action for w in report.windows]
        self.assertEqual(actions[:3], ["CONTINUE", "WATCH", "ROLLBACK"])
        self.assertEqual(report.first_rollback_window, 2)
        self.assertEqual(report.rollback_decisions[0].lane_id, "LANE-SH-CD")

    def test_remote_new_lane_gets_extra_grace_then_rolls_back_at_third_window(self) -> None:
        policy = ReplayTimingPolicy(
            window_size=400, consecutive_breach_windows=2, remote_grace_windows=1
        )
        two = replay_quotes(
            moderate_stream("LANE-REMOTE-XJ", {1, 2}, remote=True), policy=policy
        )
        self.assertFalse(two.should_rollback)
        self.assertEqual(
            [w.action for w in two.windows[:3]], ["CONTINUE", "WATCH", "ARMED"]
        )
        three = replay_quotes(
            moderate_stream("LANE-REMOTE-XJ", {1, 2, 3}, remote=True), policy=policy
        )
        self.assertTrue(three.should_rollback)
        self.assertEqual(three.first_rollback_window, 3)
        self.assertEqual(
            [w.action for w in three.windows],
            ["CONTINUE", "WATCH", "ARMED", "ROLLBACK"],
        )

    def test_severe_burst_triggers_immediate_rollback(self) -> None:
        # 单个窗口内处理臂爽约率 20%（>= 绝对阈值 2 倍）-> 立即回切
        stream = moderate_stream(
            "LANE-SEVERE", {0}, n_windows=1, per_window=400, treatment_noshows=40
        )
        policy = ReplayTimingPolicy(window_size=400)
        report = replay_quotes(stream, policy=policy)
        self.assertTrue(report.should_rollback)
        self.assertEqual(report.first_rollback_window, 0)
        self.assertIn("severe_breach", report.rollback_decisions[0].reason)

    def test_governor_reset_allows_new_trial_cycle(self) -> None:
        from freight_bid_ab.guardrail_replay.governor import RollbackTimingGovernor, WindowSignal

        gov = RollbackTimingGovernor(ReplayTimingPolicy(consecutive_breach_windows=2))
        sig = lambda w, breach=True, severe=False: WindowSignal(
            lane_id="L1", window_index=w, exposures=400, deals=400, noshows=20,
            sufficient=True, breach=breach, severe=severe, is_remote_new=False,
        )
        a1, _, state, _ = gov.observe(sig(0))
        a2, _, state, _ = gov.observe(sig(1))
        self.assertEqual(a1, "WATCH")
        self.assertEqual(a2, "ROLLBACK")
        reset = gov.reset_lane("L1")
        self.assertEqual(reset.phase, "TRIAL")
        self.assertEqual(reset.consecutive_breach_windows, 0)


class TestConcurrentVersionVoucherBinding(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "replay_concurrency.sqlite3"
        self.app = create_app(db_path=self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_atomic_routing_view_pairs_layers_and_digest(self) -> None:
        layers, digest = self.app.store.get_routing_view()
        self.assertEqual(len(layers), 3)
        self.assertEqual(digest, self.app.store.get_routing_digest())
        from freight_bid_ab.core.ab_wal_store import compute_routing_digest

        self.assertEqual(digest, compute_routing_digest(layers))

    def test_concurrent_same_version_trips_exactly_one_voucher_binds(self) -> None:
        layer_id = "layer_deposit_nudge"
        outcomes: list[tuple[int, str]] = []
        lock = threading.Lock()

        def fanout(tid: int) -> None:
            status, resp = self.app.dispatch(
                "POST", "/api/breaker/trip",
                {"layer_id": layer_id, "expected_version": 1,
                 "reason": f"fanout-{tid}", "actor": f"t-{tid}"},
            )
            with lock:
                outcomes.append((status, resp.get("error_code", "OK")))

        threads = [threading.Thread(target=fanout, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        success = [o for o in outcomes if o[0] == 200]
        conflict = [o for o in outcomes if o == (409, "ERR_VERSION_CONFLICT")]
        self.assertEqual(len(success), 1)
        self.assertEqual(len(conflict), 7)

        vouchers = self.app.store.fetch_recent_vouchers(limit=20)
        winning = next(v for v in vouchers if v["layer_id"] == layer_id and v["action"] == "TRIP")
        binding = verify_voucher_binding(self.app.store, winning)
        self.assertTrue(binding["binding_ok"], binding)
        status, routes = self.app.dispatch("GET", "/routes")
        layer = next(item for item in routes["layers"] if item["layer_id"] == layer_id)
        self.assertEqual(layer["state"], "TRIPPED")
        self.assertEqual(layer["version"], winning["new_version"])
        self.assertEqual(layer["routing_digest"], winning["routing_digest"])
        self.assertEqual(routes["routing_digest"], winning["routing_digest"])

    def test_coordinator_cycle_vouchers_all_match_effective_versions(self) -> None:
        layer_id = "layer_quote_pricing"
        coordinator = ConcurrentRollbackCoordinator.from_app(self.app)
        errors: list[str] = []
        err_lock = threading.Lock()

        def worker(tid: int) -> None:
            for cycle in range(3):
                try:
                    cred = coordinator.issue_rollback(
                        layer_id, actor=f"worker-{tid}",
                        reason=f"cycle-{tid}-{cycle}",
                        trigger_metrics={"tid": tid, "cycle": cycle},
                    )
                    status, _ = self.app.dispatch(
                        "POST", "/api/breaker/recover",
                        {"layer_id": layer_id, "expected_version": cred.effective_version,
                         "reason": "agent_test_recover", "actor": f"worker-{tid}"},
                    )
                    if status not in (200, 409):
                        with err_lock:
                            errors.append(f"recover status {status}")
                except Exception as exc:  # 并发冲突为预期
                    code = getattr(exc, "error_code", type(exc).__name__)
                    if code not in ("ERR_VERSION_CONFLICT", "ERR_INVALID_TRANSITION"):
                        with err_lock:
                            errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        verified = coordinator.verify_all()
        self.assertGreaterEqual(len(verified), 1)
        self.assertTrue(all(c.binding_ok for c in verified))
        vouchers = self.app.store.fetch_recent_vouchers(limit=500)
        self.assertTrue(vouchers, "expected at least one voucher")
        for voucher in vouchers:
            check = verify_voucher_binding(self.app.store, voucher)
            self.assertTrue(check["binding_ok"], check)
        bindings = self.app.store.list_version_bindings(limit=500)
        keys = [(b["layer_id"], b["version"]) for b in bindings]
        self.assertEqual(len(keys), len(set(keys)))

    def test_http_replay_auto_rollback_issues_bound_credential_and_fallback(self) -> None:
        quotes = moderate_stream("LANE-HTTP", {1, 2})
        status, resp = self.app.dispatch(
            "POST", "/api/ab/guardrail/replay",
            {
                "layer_id": "layer_quote_pricing",
                "experiment_id": "exp_dynamic_surge_bid",
                "quotes": quotes,
                "auto_rollback": True,
                "actor": "agent_http_test",
                "replay_policy": {"window_size": 400, "consecutive_breach_windows": 2},
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(resp["report"]["should_rollback"])
        self.assertEqual(resp["report"]["first_rollback_window"], 2)
        self.assertEqual(len(resp["credentials"]), 1)
        cred = resp["credentials"][0]
        self.assertTrue(cred["binding_ok"])
        self.assertEqual(cred["effective_version"], 2)

        status, ticket = self.app.dispatch(
            "POST", "/api/ab/route",
            {"request_id": "AGENT-R1", "driver_id": "DRV-AGENT", "lane_id": "SH-CD",
             "quote_amount": 6100.0},
        )
        self.assertEqual(status, 200)
        self.assertIn("layer_quote_pricing", ticket["fallback_layers"])
        self.assertEqual(ticket["routing_digest"], cred["routing_digest"])


class TestCliReplayCommand(unittest.TestCase):
    def test_cli_replay_json_file_exits_zero_with_rollback_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            input_path = tmp_path / "replay_input.json"
            quotes = moderate_stream("LANE-CLI", {1, 2})
            input_path.write_text(
                json.dumps({
                    "layer_id": "layer_quote_pricing",
                    "pre_history": shifted_pre_history(100_000, 0),
                    "quotes": quotes,
                    "replay_policy": {"window_size": 400, "consecutive_breach_windows": 2},
                }),
                encoding="utf-8",
            )
            out_path = tmp_path / "report.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = cli_main(["replay", "--input", str(input_path),
                                 "--output", str(out_path)])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["mode"], "replay")
            self.assertTrue(payload["report"]["should_rollback"])
            self.assertEqual(payload["report"]["first_rollback_window"], 2)
            written = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertTrue(written["report"]["should_rollback"])


if __name__ == "__main__":
    unittest.main()
