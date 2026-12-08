"""CLI 对抗演练与压测场景：平移不变性、极端比例、内存预算、回切时序、并发凭证。

被 ``python -m freight_bid_ab.cli fault-replay`` / ``bench`` 调用，也可作为
独立的端到端验收脚本使用。所有场景均为确定性构造，不依赖第三方库。
"""

from __future__ import annotations

import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

from . import (
    ConcurrentRollbackCoordinator,
    ExactWeightedRatioAccumulator,
    ReplayTimingPolicy,
    exact_sample_ratio_anomaly,
    ratio_delta_exceeds,
    ratio_meets_threshold,
    replay_quotes,
    verify_voucher_binding,
)
from .exact_ratios import Fraction


# ---------------------------------------------------------------------------
# 确定性数据构造
# ---------------------------------------------------------------------------

def _moderate_sustained_stream(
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
) -> list[dict[str, Any]]:
    """构造“中等持续异常”流水：坏窗口内处理臂爽约率约 4%（delta≈0.035）。"""
    records: list[dict[str, Any]] = []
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
            record: dict[str, Any] = {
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
                record["is_remote_new"] = True
            records.append(record)
    return records


def _shifted_pre_history(score_base: int, score_shift: int, count: int = 12) -> list[dict[str, Any]]:
    return [
        {
            "driver_id": f"P-{i}",
            "recorded_ts": 1_765_000_000 - 10_000 + i * 60,
            "phase": "pre",
            "payout_score": score_base + score_shift + i * 10,
            "pre_outcome": 0.02 + i * 0.001,
        }
        for i in range(count)
    ]


def generate_bench_quotes(n: int = 100_000, lanes: int = 12, score_offset: int = 10**12):
    """十万条报价生成器：固定线路池、健康基线 + 极稀疏爽约，极端分值偏移。"""
    lane_ids = [f"LANE-BENCH-{i:02d}" for i in range(lanes)]

    def _gen():
        for i in range(n):
            yield {
                "quote_id": f"BENCH-Q-{i:06d}",
                "lane_id": lane_ids[i % lanes],
                "arm": "control" if i % 2 == 0 else "treatment",
                "exposed": 1,
                "accepted": 1,
                "noshow": 1 if (i % 997 == 0) else 0,
                "payout_score": score_offset + i,
                "pre_covariate": 0.03,
            }

    return _gen()


# ---------------------------------------------------------------------------
# bench：内存/吞吐压测
# ---------------------------------------------------------------------------

def run_bench(
    n: int = 100_000,
    lanes: int = 12,
    window_size: int = 1000,
    budget_bytes: int = 8 * 1024 * 1024,
) -> dict[str, Any]:
    policy = ReplayTimingPolicy(window_size=window_size, memory_budget_bytes=budget_bytes)
    quotes = generate_bench_quotes(n=n, lanes=lanes)
    tracemalloc.start(2)
    started = time.perf_counter()
    report = replay_quotes(quotes, policy=policy, layer_id="layer_quote_pricing")
    elapsed = time.perf_counter() - started
    _current, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "mode": "bench",
        "records": n,
        "quotes": n,
        "lanes": lanes,
        "window_size": window_size,
        "window_count": report.window_count,
        "tracked_lane_count": report.tracked_lane_count,
        "should_rollback": report.should_rollback,
        "elapsed_ms": round(elapsed * 1000, 2),
        "records_per_second": round(n / elapsed, 1) if elapsed > 0 else None,
        "traced_peak_bytes": peak_bytes,
        "peak_memory_bytes": peak_bytes,
        "extra_peak_memory_bytes": peak_bytes,
        "peak_bytes": peak_bytes,
        "traced_peak_mib": round(peak_bytes / 1024 / 1024, 4),
        "peak_memory_mib": round(peak_bytes / 1024 / 1024, 4),
        "memory_budget_bytes": budget_bytes,
        "budget_bytes": budget_bytes,
        "memory_budget_mib": budget_bytes / 1024 / 1024,
        "budget_mib": budget_bytes / 1024 / 1024,
        "within_memory_budget": peak_bytes <= budget_bytes,
        "pass": peak_bytes <= budget_bytes,
        "ok": peak_bytes <= budget_bytes,
        "tracemalloc_note": "peak Python traced allocations during streaming replay (input is a generator, no full table materialized)",
    }


# ---------------------------------------------------------------------------
# fault-replay：五项对抗验收
# ---------------------------------------------------------------------------

def _check(name: str, passed: bool, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"name": name, "passed": bool(passed), "detail": detail or {}}


def check_shift_invariance() -> dict[str, Any]:
    policy = ReplayTimingPolicy(window_size=400, consecutive_breach_windows=2, remote_grace_windows=1)
    base_records = _moderate_sustained_stream("LANE-INV-SH", {1, 2}, score_shift=0)
    shifted_records = _moderate_sustained_stream("LANE-INV-SH", {1, 2}, score_shift=10**12)
    pre0 = _shifted_pre_history(100_000, 0)
    pre1 = _shifted_pre_history(100_000, 10**12)

    r0 = replay_quotes(base_records, pre_history=pre0, policy=policy, experiment_start_ts=1_765_000_000)
    r1 = replay_quotes(shifted_records, pre_history=pre1, policy=policy, experiment_start_ts=1_765_000_000,
                       score_shift_applied=10**12)

    actions0 = [w.action for w in r0.windows]
    actions1 = [w.action for w in r1.windows]
    theta_diff = abs(float(r0.calibration["theta"]) - float(r1.calibration["theta"]))
    cuped_max_diff = max(
        (abs(a.cuped_delta - b.cuped_delta) for a, b in zip(r0.windows, r1.windows)),
        default=0.0,
    )
    decision_windows0 = [(d.window_index, d.action) for d in r0.rollback_decisions]
    decision_windows1 = [(d.window_index, d.action) for d in r1.rollback_decisions]
    passed = (
        r0.should_rollback == r1.should_rollback is True
        and r0.first_rollback_window == r1.first_rollback_window == 2
        and actions0 == actions1
        and decision_windows0 == decision_windows1
        and theta_diff < 1e-9
        and cuped_max_diff < 1e-8
    )

    # 健康稀疏场景同样不应因偏移产生回切
    sparse0 = _moderate_sustained_stream("LANE-INV-HEALTHY", set(), score_shift=0)
    sparse1 = _moderate_sustained_stream("LANE-INV-HEALTHY", set(), score_shift=10**15)
    h0 = replay_quotes(sparse0, pre_history=_shifted_pre_history(100_000, 0), policy=policy)
    h1 = replay_quotes(sparse1, pre_history=_shifted_pre_history(100_000, 10**15), policy=policy)
    healthy_invariant = (not h0.should_rollback) and (not h1.should_rollback) and [w.action for w in h0.windows] == [w.action for w in h1.windows]
    passed = passed and healthy_invariant

    return _check(
        "shift_invariant_calibration_and_rollback",
        passed,
        {
            "shift": 10**12,
            "theta_base": r0.calibration["theta"],
            "theta_shifted": r1.calibration["theta"],
            "theta_abs_diff": theta_diff,
            "cuped_delta_max_abs_diff": cuped_max_diff,
            "actions_base": actions0,
            "actions_shifted": actions1,
            "first_rollback_window": r0.first_rollback_window,
            "decision_windows": decision_windows0,
            "healthy_sparse_no_rollback_under_shift": healthy_invariant,
        },
    )


def check_extreme_ratio_exactness() -> dict[str, Any]:
    boundary_ok = ratio_meets_threshold(17, 200, "0.085")
    boundary_below = ratio_meets_threshold(16, 200, "0.085")
    delta_ok = ratio_delta_exceeds(24, 125, 4, 120, 0.015)

    srm_dirty = exact_sample_ratio_anomaly(
        {"exp_baseline_pricing": 6120, "exp_dynamic_surge_bid": 1840, "exp_backhaul_discount": 2040},
        {"exp_baseline_pricing": 0.50, "exp_dynamic_surge_bid": 0.30, "exp_backhaul_discount": 0.20},
        max_relative_drift="0.10",
    )
    srm_balanced = exact_sample_ratio_anomaly(
        {"a": 5000, "b": 3000, "c": 2000},
        {"a": 0.5, "b": 0.3, "c": 0.2},
        max_relative_drift="0.10",
    )

    # 极端分值（1e18 量级整数）加权比例必须精确：手工两样本可核验
    W = 10**18
    acc = ExactWeightedRatioAccumulator()
    acc.add(W + 1, 1)   # 分子权重 W+1，正样本
    acc.add(W + 3, 0)   # 分母权重 W+3，非正
    expected_ratio = Fraction(W + 1, 2 * W + 4)
    weighted_exact_ok = acc.ratio == expected_ratio
    # float 路径在该量级已无法区分 W+1 / W+3
    float_collapses = float(W + 1) == float(W + 3) == float(W)

    # 十万条极端分值流式加权累加不丢精度（状态 O(1)）
    big = ExactWeightedRatioAccumulator()
    for i in range(100_000):
        big.add(W + (i % 7), 1 if i < 8500 else 0)
    big_ratio = big.ratio

    passed = (
        boundary_ok and not boundary_below and delta_ok
        and srm_dirty["is_anomaly"] and not srm_balanced["is_anomaly"]
        and weighted_exact_ok and float_collapses
    )
    return _check(
        "extreme_score_exact_ratio_no_miss",
        passed,
        {
            "boundary_17_200_>=_0.085": boundary_ok,
            "boundary_16_200_>=_0.085": boundary_below,
            "delta_spike_exact": delta_ok,
            "dirty_srm_flagged": srm_dirty["is_anomaly"],
            "balanced_srm_clean": not srm_balanced["is_anomaly"],
            "extreme_weighted_ratio_exact": f"{acc.ratio.numerator}/{acc.ratio.denominator}",
            "extreme_float_collapses_perturbations": float_collapses,
            "100k_extreme_weighted_ratio": f"{big_ratio.numerator}/{big_ratio.denominator}",
            "100k_extreme_weighted_ratio_float": float(big_ratio),
        },
    )


def check_memory_budget() -> dict[str, Any]:
    bench = run_bench(n=100_000)
    return _check(
        "100k_replay_extra_peak_memory_le_8mib",
        bench["within_memory_budget"],
        bench,
    )


def check_remote_lane_timing() -> dict[str, Any]:
    policy = ReplayTimingPolicy(window_size=1000, consecutive_breach_windows=2, remote_grace_windows=1)

    # 偏远新线 + 3000 条中仅 4 个孤立爽约（分散在不同窗口）-> 绝不立即回切
    sparse: list[dict[str, Any]] = []
    for i in range(3000):
        sparse.append({
            "quote_id": f"REMOTE-Q-{i}",
            "lane_id": "LANE-REMOTE-XJ",
            "arm": "treatment" if i % 2 else "control",
            "exposed": 1, "accepted": 1,
            "noshow": 1 if i in (37, 412, 1500, 2700) else 0,
            "payout_score": 5000 + (i % 7),
            "is_remote_new": True,
        })
    r_sparse = replay_quotes(sparse, policy=policy)
    sparse_ok = (
        not r_sparse.should_rollback
        and r_sparse.lane_states[0].phase == "TRIAL"
        and r_sparse.lane_states[0].isolated_noshow_events >= 4
    )

    # 普通线路连续 2 个坏窗口 -> 在第 2 个确认窗口回切（第 1 个仅 WATCH）
    r_normal = replay_quotes(_moderate_sustained_stream("LANE-SH-CD", {1, 2}), policy=policy)
    normal_actions = [w.action for w in r_normal.windows]
    normal_ok = (
        r_normal.should_rollback and r_normal.first_rollback_window == 2
        and normal_actions[1] == "WATCH" and normal_actions[2] == "ROLLBACK"
    )

    # 偏远新线同样 2 个坏窗口因宽限（需 3 连）不回切：第 2 个坏窗口只到 ARMED；
    # 随后的健康窗口清零连续计数（hysteresis）。3 连时在第 3 窗口回切。
    r_remote2 = replay_quotes(
        _moderate_sustained_stream("LANE-REMOTE-XJ", {1, 2}, remote=True), policy=policy
    )
    r_remote3 = replay_quotes(
        _moderate_sustained_stream("LANE-REMOTE-XJ", {1, 2, 3}, remote=True), policy=policy
    )
    remote2_actions = [w.action for w in r_remote2.windows]
    remote_grace_ok = (
        not r_remote2.should_rollback
        and remote2_actions[:3] == ["CONTINUE", "WATCH", "ARMED"]
        and r_remote2.windows[2].consecutive_breach_windows == 2
        and r_remote3.should_rollback
        and r_remote3.first_rollback_window == 3
        and [w.action for w in r_remote3.windows] == ["CONTINUE", "WATCH", "ARMED", "ROLLBACK"]
    )

    return _check(
        "guardrail_decides_rollback_timing_for_remote_new_lanes",
        sparse_ok and normal_ok and remote_grace_ok,
        {
            "sparse_remote_no_rollback": sparse_ok,
            "sparse_remote_isolated_events": r_sparse.lane_states[0].isolated_noshow_events,
            "normal_lane_actions": normal_actions,
            "normal_first_rollback_window": r_normal.first_rollback_window,
            "remote_two_bad_windows_actions": remote2_actions,
            "remote_two_bad_windows_no_rollback": (not r_remote2.should_rollback),
            "remote_three_bad_windows_rollback_at": r_remote3.first_rollback_window,
            "remote_three_actions": [w.action for w in r_remote3.windows],
        },
    )


def check_concurrent_version_binding(db_path: str | Path | None = None) -> dict[str, Any]:
    import threading

    from ..server import create_app

    tmp_dir: tempfile.TemporaryDirectory | None = None
    if db_path is None:
        tmp_dir = tempfile.TemporaryDirectory(prefix="freight_fault_concurrency_")
        db_path = Path(tmp_dir.name) / "concurrency.sqlite3"
    app = create_app(db_path=db_path)

    detail: dict[str, Any] = {}
    try:
        # ---- 场景 A：8 线程用同一 expected_version=1 并发切同一层 ----
        layer_a = "layer_deposit_nudge"
        outcomes: list[tuple[int, str]] = []
        outcomes_lock = threading.Lock()

        def fanout_trip(tid: int) -> None:
            status, resp = app.dispatch(
                "POST",
                "/api/breaker/trip",
                {
                    "layer_id": layer_a,
                    "expected_version": 1,
                    "reason": f"concurrent_fanout_{tid}",
                    "actor": f"fanout-{tid}",
                },
            )
            with outcomes_lock:
                outcomes.append((status, resp.get("error_code", "OK")))

        threads = [threading.Thread(target=fanout_trip, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        success = [item for item in outcomes if item[0] == 200]
        conflicts = [item for item in outcomes if item[0] == 409 and item[1] == "ERR_VERSION_CONFLICT"]
        fanout_ok = len(success) == 1 and len(conflicts) == 7
        detail["fanout_outcomes"] = outcomes

        routes_status, routes = app.dispatch("GET", "/routes")
        layer_view = next(item for item in routes["layers"] if item["layer_id"] == layer_a)
        winning_voucher = app.journal.query_journal(limit=50, kind="voucher").vouchers[0]
        binding = verify_voucher_binding(app.store, winning_voucher)
        fanout_binding_ok = (
            binding["binding_ok"]
            and layer_view["version"] == winning_voucher["new_version"] == 2
            and layer_view["state"] == "TRIPPED"
            and routes["routing_digest"] == winning_voucher["routing_digest"] == layer_view["routing_digest"]
        )
        detail["fanout_winning_voucher"] = {
            "voucher_id": winning_voucher["voucher_id"],
            "new_version": winning_voucher["new_version"],
            "routing_digest": winning_voucher["routing_digest"],
        }
        detail["fanout_binding"] = binding

        # ---- 场景 B：协调器多线程 trip/recover 循环，凭证必须全部对得上 ----
        layer_b = "layer_quote_pricing"
        coordinator = ConcurrentRollbackCoordinator.from_app(app)
        errors: list[str] = []
        errors_lock = threading.Lock()

        def cycle_worker(tid: int, cycles: int) -> None:
            for k in range(cycles):
                try:
                    cred = coordinator.issue_rollback(
                        layer_b,
                        actor=f"cycle-{tid}",
                        reason=f"fault_suite_cycle_{tid}_{k}",
                        trigger_metrics={"thread": tid, "cycle": k},
                    )
                    rec_status, _rec = app.dispatch(
                        "POST",
                        "/api/breaker/recover",
                        {
                            "layer_id": layer_b,
                            "expected_version": cred.effective_version,
                            "reason": "fault_suite_recover",
                            "actor": f"cycle-{tid}",
                        },
                    )
                    if rec_status not in (200, 409):
                        with errors_lock:
                            errors.append(f"recover status {rec_status}")
                except Exception as exc:  # 并发冲突是预期内的，记录非冲突异常
                    code = getattr(exc, "error_code", type(exc).__name__)
                    if code not in ("ERR_VERSION_CONFLICT", "ERR_INVALID_TRANSITION"):
                        with errors_lock:
                            errors.append(f"{type(exc).__name__}: {exc}")

        workers = [threading.Thread(target=cycle_worker, args=(i, 4)) for i in range(8)]
        for t in workers:
            t.start()
        for t in workers:
            t.join()

        verified = coordinator.verify_all()
        coord_binding_ok = all(cred.binding_ok for cred in verified) and len(verified) >= 1

        # 台账中每张凭证都必须能在版本绑定表中找到一致记录
        all_vouchers = app.store.fetch_recent_vouchers(limit=500)
        voucher_checks = [verify_voucher_binding(app.store, v) for v in all_vouchers]
        vouchers_binding_ok = all(item["binding_ok"] for item in voucher_checks)
        versions = [
            (row["layer_id"], int(row["version"]))
            for row in app.store.list_version_bindings(limit=500)
        ]
        unique_versions = len(versions) == len(set(versions))

        # 并发期间路由裁决单的摘要必须与原子视图一致（抽样最新裁决）
        route_ok = True
        route_detail: dict[str, Any] = {}
        for req_id, driver, lane in [
            ("CONC-R-1", "DRV-C1", "SH-CD"),
            ("CONC-R-2", "DRV-C2", "GZ-WH"),
        ]:
            status, ticket = app.dispatch(
                "POST", "/api/ab/route",
                {"request_id": req_id, "driver_id": driver, "lane_id": lane, "quote_amount": 6100.0},
            )
            _layers, digest = app.store.get_routing_view()
            # 裁决单内每个 assignment 的 layer_version/state 必须属于该摘要快照
            route_ok = route_ok and status == 200 and ticket["routing_digest"] == digest
            route_detail[req_id] = {"status": status, "digest_match": ticket["routing_digest"] == digest}

        passed = (
            fanout_ok and fanout_binding_ok and coord_binding_ok
            and vouchers_binding_ok and unique_versions and route_ok and not errors
        )
        detail.update({
            "coordinator_credentials": len(verified),
            "coordinator_all_binding_ok": coord_binding_ok,
            "journal_voucher_count": len(all_vouchers),
            "all_journal_vouchers_binding_ok": vouchers_binding_ok,
            "version_bindings_unique": unique_versions,
            "binding_versions": versions,
            "route_snapshot_consistency": route_detail,
            "unexpected_errors": errors[:10],
        })
        return _check("concurrent_version_voucher_binding", passed, detail)
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


def run_fault_replay_suite(db_path: str | Path | None = None) -> dict[str, Any]:
    """运行全部五项对抗验收，返回结构化报告（CLI 与测试均可调用）。"""
    started = time.perf_counter()
    checks: list[dict[str, Any]] = [
        check_shift_invariance(),
        check_extreme_ratio_exactness(),
        check_memory_budget(),
        check_remote_lane_timing(),
        check_concurrent_version_binding(db_path=db_path),
    ]
    passed_count = sum(1 for item in checks if item["passed"])
    return {
        "mode": "fault-replay",
        "ok": passed_count == len(checks),
        "passed_checks": passed_count,
        "total_checks": len(checks),
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        "checks": checks,
    }
