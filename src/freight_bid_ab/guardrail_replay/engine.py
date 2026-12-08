"""有界内存的十万条报价流式护栏回放引擎。

设计约束：

* 逐条消费可迭代报价流（生成器/JSONL 文件均可），绝不物化整表；
* 每个线路窗口只保留 O(1) 的计数与 Welford/精确分数累加器；
* 线路状态使用有界 LRU，窗口证据仅保留最近 ``max_retained_windows`` 条；
* 所有比例裁决走 :mod:`guardrail_replay.exact_ratios` 的整数交叉相乘；
* 校准使用锚点中心化的 :class:`ShiftInvariantCalibration`，对整体分值抬高不变；
* 回切时机完全交给 :class:`RollbackTimingGovernor`，引擎只在其签发
  ``ROLLBACK`` 时产出 :class:`RollbackDecision` 并可选调用 ``rollback_sink``
  （由并发协调器绑定到实际生效的熔断版本与凭证）。
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections import OrderedDict
from fractions import Fraction
from typing import Any, Callable, Iterable, Mapping, Sequence

from ..noshow_guardrail.contracts import PrePeriodRecord, TemporalLeakageError
from ..noshow_guardrail.guardrail_eval import WelfordAccumulator
from .calibration import ShiftInvariantCalibration, fit_shift_invariant_cuped
from .contracts import (
    ACTION_ROLLBACK,
    ReplayPolicyError,
    ReplayQuote,
    ReplayReport,
    ReplayTimingPolicy,
    RollbackDecision,
    WindowEvidence,
)
from .exact_ratios import (
    NumberLike,
    ratio_delta_exceeds,
    ratio_meets_threshold,
    threshold_fraction,
    to_exact,
)
from .governor import RollbackTimingGovernor, WindowSignal

CONTROL_ALIASES = (
    "control", "ctrl", "c", "baseline", "base", "control_group",
    "exp_baseline_pricing", "exp_baseline_control", "baseline_v0",
    "base_v0", "deposit_base_v0", "rank_base_v0",
)
TREATMENT_ALIASES = (
    "treatment", "trt", "t", "test", "experiment", "exp", "surge",
    "treatment_group", "exp_dynamic_surge_bid", "exp_surge",
    "surge_bid_v2", "deadhead_guard_v3", "soft_hold_v1",
    "credit_tier_v2", "eta_rel_v1",
)

_HISTORY_X_KEYS = ("payout_score", "claim_score", "score", "historical_score", "pre_noshow_rate", "pre_covariate")
_HISTORY_Y_KEYS = ("pre_outcome", "outcome", "noshow_rate", "pre_result", "result")

MAX_RETAINED_WINDOWS = 512

RollbackSink = Callable[[RollbackDecision, "WindowEvidence"], Any]


def resolve_arm_role(arm: str, aliases: Mapping[str, str] | None = None) -> str:
    """把记录中的臂标签归一为 ``control`` / ``treatment`` / ``other``。"""
    if aliases and arm in aliases:
        return aliases[arm]
    lowered = str(arm).strip().lower()
    if lowered in CONTROL_ALIASES or any(token in lowered for token in ("control", "ctrl", "baseline")):
        return "control"
    if lowered in TREATMENT_ALIASES or any(token in lowered for token in ("treatment", "trt", "experiment", "surge")):
        return "treatment"
    return "other"


def coerce_pre_history(
    pre_history: Sequence[Any] | None,
    experiment_start_ts: int = 0,
    strict_temporal_guard: bool = False,
) -> list[tuple[NumberLike, float]]:
    """把多种历史形态（dict / PrePeriodRecord / 二元组）归一为 (赔付分 X, 结果 Y)。"""
    if not pre_history:
        return []
    pairs: list[tuple[NumberLike, float]] = []
    offending: list[dict[str, Any]] = []
    for rec in pre_history:
        ts = 0
        phase = "pre"
        if isinstance(rec, PrePeriodRecord):
            ts = rec.recorded_ts
            phase = rec.phase
            x: NumberLike = rec.pre_noshow_rate
            y = rec.pre_outcome
        elif isinstance(rec, (tuple, list)) and len(rec) >= 2:
            x, y = rec[0], rec[1]
        elif isinstance(rec, Mapping):
            ts = int(rec.get("recorded_ts", 0) or 0)
            phase = str(rec.get("phase", "pre"))
            x = next((rec[k] for k in _HISTORY_X_KEYS if k in rec and rec[k] is not None), 0)
            y = next((rec[k] for k in _HISTORY_Y_KEYS if k in rec and rec[k] is not None), 0.0)
        else:
            # 兼容带属性的简单对象
            x = getattr(rec, "payout_score", getattr(rec, "pre_noshow_rate", 0.0))
            y = getattr(rec, "pre_outcome", getattr(rec, "outcome", 0.0))
            ts = int(getattr(rec, "recorded_ts", 0) or 0)
            phase = str(getattr(rec, "phase", "pre"))

        if experiment_start_ts and (ts >= experiment_start_ts or phase != "pre"):
            offending.append({"recorded_ts": ts, "phase": phase})
            continue
        pairs.append((x, float(y)))
    if offending and strict_temporal_guard:
        raise TemporalLeakageError(experiment_start_ts=experiment_start_ts, offending_records=offending)
    return pairs


class _RoleBucket:
    __slots__ = (
        "role", "records", "exposures", "deals", "noshows",
        "raw_acc", "cuped_acc", "score_num", "score_den",
    )

    def __init__(self, role: str) -> None:
        self.role = role
        self.records = 0
        self.exposures = 0
        self.deals = 0
        self.noshows = 0
        self.raw_acc = WelfordAccumulator()
        self.cuped_acc = WelfordAccumulator()
        self.score_num: Fraction = Fraction(0)
        self.score_den: Fraction = Fraction(0)


class _WindowBucket:
    __slots__ = ("lane_id", "window_index", "start_seq", "end_seq", "record_count", "roles", "remote_flag")

    def __init__(self, lane_id: str, window_index: int, seq: int) -> None:
        self.lane_id = lane_id
        self.window_index = window_index
        self.start_seq = seq
        self.end_seq = seq
        self.record_count = 0
        self.remote_flag: bool | None = None
        self.roles: dict[str, _RoleBucket] = {
            "control": _RoleBucket("control"),
            "treatment": _RoleBucket("treatment"),
            "other": _RoleBucket("other"),
        }

    def add(
        self,
        quote: ReplayQuote,
        covariate: NumberLike | float,
        calibration: ShiftInvariantCalibration | None,
        arm_roles: Mapping[str, str] | None = None,
    ) -> None:
        self.record_count += 1
        self.end_seq = quote.seq or self.end_seq
        if quote.is_remote_new is not None:
            self.remote_flag = bool(quote.is_remote_new) or bool(self.remote_flag)
        role = resolve_arm_role(quote.arm, arm_roles)
        bucket = self.roles[role]
        bucket.records += 1
        bucket.exposures += quote.exposed
        bucket.deals += quote.accepted
        bucket.noshows += quote.noshow
        outcome = (quote.noshow / quote.accepted) if quote.accepted > 0 else 0.0
        bucket.raw_acc.add(outcome)
        if calibration is not None and calibration.count > 0:
            adjusted = calibration.cuped_adjust(outcome, covariate)
        else:
            adjusted = outcome
        bucket.cuped_acc.add(adjusted)
        try:
            score_exact = to_exact(quote.payout_score)
        except (TypeError, ValueError):
            score_exact = Fraction(0)
        bucket.score_num += score_exact * quote.noshow
        bucket.score_den += score_exact * quote.accepted


class GuardrailReplayer:
    """流式回放器：``process`` 逐条喂入，或直接 ``run`` 消费整个可迭代流。"""

    def __init__(
        self,
        policy: ReplayTimingPolicy | dict[str, Any] | None = None,
        *,
        layer_id: str = "layer_quote_pricing",
        experiment_id: str = "exp_dynamic_surge_bid",
        experiment_start_ts: int = 0,
        arm_roles: Mapping[str, str] | None = None,
        rollback_sink: RollbackSink | None = None,
    ) -> None:
        if isinstance(policy, ReplayTimingPolicy):
            self.policy = policy
        elif isinstance(policy, dict):
            self.policy = ReplayTimingPolicy.from_dict(policy)
        else:
            self.policy = ReplayTimingPolicy()
        self.layer_id = layer_id
        self.experiment_id = experiment_id
        self.experiment_start_ts = experiment_start_ts
        self.arm_roles = dict(arm_roles) if arm_roles else None
        self.rollback_sink = rollback_sink
        self.governor = RollbackTimingGovernor(self.policy)
        self.calibration: ShiftInvariantCalibration | None = None

        self._buckets: "OrderedDict[tuple[str, int], _WindowBucket]" = OrderedDict()
        self._lane_open_key: dict[str, tuple[str, int]] = {}
        self._lane_record_count: "OrderedDict[str, int]" = OrderedDict()
        self._window_seq: int = 0
        self._windows: list[WindowEvidence] = []
        self._dropped_windows = 0
        self._decisions: list[RollbackDecision] = []
        self._exact_guard_hits = 0
        self._open_window_evictions = 0
        self._total_records = 0
        self._total_exposures = 0
        self._total_deals = 0
        self._total_noshows = 0
        self._started_at = time.perf_counter()
        self._finished = False

    def _bump_lane_count(self, lane_id: str) -> int:
        """有界 LRU 的每线路序号计数：线路基数再大也不保留无限字典。"""
        counts = self._lane_record_count
        count = counts.get(lane_id, 0) + 1
        counts[lane_id] = count
        counts.move_to_end(lane_id)
        cap = self.policy.max_tracked_lanes
        while len(counts) > cap:
            counts.popitem(last=False)
        return count

    def _evict_open_buckets(self) -> None:
        """开放窗口桶超过上限时，按 LRU 提前结算最久未活动的桶，保证内存有界。

        被提前结算的通常是样本极少的冷线路窗口；样本不足时时序治理器只观察不回切，
        因此该截断不会制造误判。
        """
        cap = self.policy.max_open_windows
        while len(self._buckets) > cap:
            oldest_key = next(iter(self._buckets))
            self._open_window_evictions += 1
            self._finalize_bucket(oldest_key)

    # ---- 校准 ----
    def fit_calibration(self, pre_history: Sequence[Any] | None, strict: bool = False) -> ShiftInvariantCalibration:
        pairs = coerce_pre_history(pre_history, self.experiment_start_ts, strict_temporal_guard=strict)
        self.calibration = fit_shift_invariant_cuped(pairs)
        return self.calibration

    def _covariate_for(self, quote: ReplayQuote) -> NumberLike | float:
        if quote.pre_covariate is not None:
            return quote.pre_covariate
        return quote.payout_score

    # ---- 逐条流式处理 ----
    def process(self, record: Any) -> WindowEvidence | RollbackDecision | None:
        quote = record if isinstance(record, ReplayQuote) else ReplayQuote.from_dict(record)
        self._total_records += 1
        self._total_exposures += quote.exposed
        self._total_deals += quote.accepted
        self._total_noshows += quote.noshow
        lane_seq = self._bump_lane_count(quote.lane_id)

        if quote.window_index is not None:
            wid = int(quote.window_index)
        else:
            # 第 1..window_size 条属于窗口 0，保证每块恰好 window_size 条
            wid = (lane_seq - 1) // self.policy.window_size
        key = (quote.lane_id, wid)
        open_key = self._lane_open_key.get(quote.lane_id)
        if open_key is not None and open_key != key:
            # 显式窗口边界切换：先结算上一个开放窗口
            self._finalize_bucket(open_key)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _WindowBucket(quote.lane_id, wid, quote.seq or self._total_records)
            self._buckets[key] = bucket
            self._lane_open_key[quote.lane_id] = key
        self._buckets.move_to_end(key)
        self._evict_open_buckets()
        covariate = quote.pre_covariate if quote.pre_covariate is not None else quote.payout_score
        bucket.add(quote, covariate, self.calibration, self.arm_roles)

        # 固定条数分块满窗即结算（显式窗口不在此自动结算）
        if quote.window_index is None and bucket.record_count >= self.policy.window_size:
            return self._finalize_bucket(key)
        return None

    def flush(self) -> list[WindowEvidence]:
        """结算所有未关闭窗口并返回本次新产出的窗口证据。"""
        produced: list[WindowEvidence] = []
        for key in list(self._buckets.keys()):
            evidence = self._finalize_bucket(key)
            if evidence is not None:
                produced.append(evidence)
        return produced

    def run(
        self,
        quotes: Iterable[Any],
        pre_history: Sequence[Any] | None = None,
        *,
        strict_temporal_guard: bool = False,
        score_shift_applied: NumberLike | None = None,
    ) -> ReplayReport:
        if pre_history is not None:
            self.fit_calibration(pre_history, strict=strict_temporal_guard)
        for record in quotes:
            self.process(record)
        self.flush()
        return self.build_report(score_shift_applied=score_shift_applied)

    # ---- 窗口评估 + 时序裁决 ----
    def _finalize_bucket(self, key: tuple[str, int]) -> WindowEvidence | None:
        bucket = self._buckets.pop(key, None)
        self._lane_open_key.pop(bucket.lane_id if bucket else key[0], None)
        if bucket is None:
            return None
        evidence, decision = self._evaluate_bucket(bucket)
        self._windows.append(evidence)
        if len(self._windows) > MAX_RETAINED_WINDOWS:
            self._windows.pop(0)
            self._dropped_windows += 1
        if evidence.breach_reasons:
            self._exact_guard_hits += 1
        if decision is not None:
            self._decisions.append(decision)
            if self.rollback_sink is not None:
                self.rollback_sink(decision, evidence)
        return evidence

    def _evaluate_bucket(self, bucket: _WindowBucket) -> tuple[WindowEvidence, RollbackDecision | None]:
        p = self.policy
        c = bucket.roles["control"]
        t = bucket.roles["treatment"]
        other = bucket.roles["other"]

        c_rate = (c.noshows / c.deals) if c.deals > 0 else 0.0
        t_rate = (t.noshows / t.deals) if t.deals > 0 else 0.0
        ns_delta = t_rate - c_rate
        c_deal_rate = (c.deals / c.exposures) if c.exposures > 0 else 0.0
        t_deal_rate = (t.deals / t.exposures) if t.exposures > 0 else 0.0
        deal_delta = t_deal_rate - c_deal_rate

        c_cuped_mean = c.cuped_acc.summarize().mean if c.cuped_acc.count else 0.0
        t_cuped_mean = t.cuped_acc.summarize().mean if t.cuped_acc.count else 0.0
        cuped_delta = t_cuped_mean - c_cuped_mean
        se_sq = 0.0
        if c.cuped_acc.count:
            cs = c.cuped_acc.summarize()
            se_sq += cs.variance / cs.count
        if t.cuped_acc.count:
            ts = t.cuped_acc.summarize()
            se_sq += ts.variance / ts.count
        se = se_sq ** 0.5 if se_sq > 0 else 0.0
        z = cuped_delta / se if se > 1e-12 else 0.0

        reasons: list[str] = []
        # 1) 爽约率增量：精确分数比较 + 统计/强增量确认（与既有护栏语义一致）
        spike_exact = ratio_delta_exceeds(
            t.noshows, t.deals, c.noshows, c.deals, p.max_noshow_rate_delta, direction="above"
        )
        strong_threshold = threshold_fraction(p.max_noshow_rate_delta) * Fraction(3, 2)
        strong_exact = ratio_delta_exceeds(
            t.noshows, t.deals, c.noshows, c.deals, strong_threshold, direction="above"
        )
        z_ok = z >= p.z_threshold
        if spike_exact and (z_ok or strong_exact):
            delta_f = Fraction(t.noshows, t.deals) - Fraction(c.noshows, c.deals) if (t.deals and c.deals) else Fraction(ns_delta)
            reasons.append(f"noshow_rate_spike:delta={float(delta_f):.6f}>={p.max_noshow_rate_delta:.4f}")

        # 2) 绝对爽约率：整数交叉相乘，极端分值/边界不丢判
        abs_breach = ratio_meets_threshold(t.noshows, t.deals, p.max_noshow_rate_absolute)
        if abs_breach:
            reasons.append(f"noshow_rate_absolute_breach:{t_rate:.6f}>={p.max_noshow_rate_absolute:.4f}")

        # 3) 成交率下滑
        deal_limit = threshold_fraction(p.min_deal_rate_delta)
        deal_diff_exact = (
            Fraction(t.deals, t.exposures) if t.exposures > 0 else Fraction(0)
        ) - (Fraction(c.deals, c.exposures) if c.exposures > 0 else Fraction(0))
        if deal_diff_exact <= deal_limit:
            reasons.append(f"deal_rate_drop:delta={float(deal_diff_exact):.6f}<={p.min_deal_rate_delta:.4f}")

        # 4) 极端赔付分加权比例异常（精确分数求和，防浮点精度漏判）
        weighted_ratio = float(t.score_num / t.score_den) if t.score_den > 0 else 0.0
        weighted_anomaly = False
        if p.use_score_weighted_ratio and t.score_den > 0:
            weighted_anomaly = (t.score_num / t.score_den) >= threshold_fraction(p.max_noshow_rate_absolute)
            if weighted_anomaly:
                reasons.append(
                    f"score_weighted_noshow_ratio_breach:exact={t.score_num}/{t.score_den}"
                )

        sufficient = (
            c.exposures >= p.min_window_exposures
            and t.exposures >= p.min_window_exposures
            and t.deals > 0
        )
        breach = bool(reasons)
        severity = "CRITICAL" if breach else ("INSUFFICIENT_DATA" if not sufficient else "HEALTHY")

        # 严重爆发：绝对率 >= 阈值 * 倍数，或增量 >= 增量阈值 * 倍数
        severe_abs = threshold_fraction(p.max_noshow_rate_absolute) * threshold_fraction(
            p.severe_absolute_multiplier
        )
        severe_delta = threshold_fraction(p.max_noshow_rate_delta) * threshold_fraction(
            p.severe_delta_multiplier
        )
        t_abs_f = Fraction(t.noshows, t.deals) if t.deals > 0 else Fraction(0)
        delta_f = (
            (Fraction(t.noshows, t.deals) if t.deals > 0 else Fraction(0))
            - (Fraction(c.noshows, c.deals) if c.deals > 0 else Fraction(0))
        )
        severe = bool(
            sufficient
            and (
                (t.deals > 0 and t_abs_f >= severe_abs)
                or delta_f >= severe_delta
                or math_is_finite(z) and z >= 5.0
            )
        )

        lane_state = self.governor.get_state(bucket.lane_id)
        phase_before = lane_state.phase
        signal = WindowSignal(
            lane_id=bucket.lane_id,
            window_index=bucket.window_index,
            exposures=c.exposures + t.exposures + other.exposures,
            deals=c.deals + t.deals + other.deals,
            noshows=c.noshows + t.noshows + other.noshows,
            sufficient=sufficient,
            breach=breach,
            severe=severe,
            is_remote_new=bool(bucket.remote_flag),
            isolated_noshows=(c.noshows + t.noshows + other.noshows) if not breach else 0,
            seq=bucket.end_seq,
            reason_detail=";".join(reasons),
        )
        action, action_reason, state, required_streak = self.governor.observe(signal)

        delta_exact_str = f"{delta_f.numerator}/{delta_f.denominator}"
        evidence = WindowEvidence(
            window_index=bucket.window_index,
            lane_id=bucket.lane_id,
            start_seq=bucket.start_seq,
            end_seq=bucket.end_seq,
            record_count=bucket.record_count,
            exposures=c.exposures + t.exposures + other.exposures,
            deals=c.deals + t.deals + other.deals,
            noshows=c.noshows + t.noshows + other.noshows,
            control_exposures=c.exposures,
            control_deals=c.deals,
            control_noshows=c.noshows,
            treatment_exposures=t.exposures,
            treatment_deals=t.deals,
            treatment_noshows=t.noshows,
            noshow_rate=t_rate,
            control_noshow_rate=c_rate,
            treatment_noshow_rate=t_rate,
            noshow_rate_delta_exact=delta_exact_str,
            noshow_rate_delta=ns_delta,
            deal_rate_delta=deal_delta,
            z_score=z,
            cuped_delta=cuped_delta,
            score_weighted_ratio=weighted_ratio,
            score_weighted_anomaly=weighted_anomaly,
            breach_reasons=tuple(reasons),
            is_remote_new=state.is_remote_new,
            sufficient=sufficient,
            severity=severity,
            governor_phase_before=phase_before,
            governor_phase_after=state.phase,
            consecutive_breach_windows=state.consecutive_breach_windows,
            required_streak=required_streak,
            action=action,
            action_reason=action_reason,
        )

        decision: RollbackDecision | None = None
        if action == ACTION_ROLLBACK:
            self._window_seq += 1
            fp = hashlib.sha256(
                f"{self.layer_id}|{self.experiment_id}|{self.policy_fingerprint()}".encode("utf-8")
            ).hexdigest()[:16]
            decision = RollbackDecision(
                decision_id=f"RBD-{uuid.uuid4().hex[:12].upper()}",
                lane_id=bucket.lane_id,
                window_index=bucket.window_index,
                seq=bucket.end_seq,
                action=ACTION_ROLLBACK,
                reason=action_reason,
                evidence={
                    "window_index": bucket.window_index,
                    "noshow_rate_delta": round(ns_delta, 8),
                    "noshow_rate_delta_exact": delta_exact_str,
                    "treatment_noshow_rate": round(t_rate, 8),
                    "control_noshow_rate": round(c_rate, 8),
                    "breach_reasons": list(reasons),
                    "severe": severe,
                    "consecutive_breach_windows": state.consecutive_breach_windows,
                    "required_streak": required_streak,
                    "policy_fingerprint": fp,
                },
                policy_fingerprint=fp,
                created_order=self._window_seq,
            )
        return evidence, decision

    def policy_fingerprint(self) -> str:
        import json

        return hashlib.sha256(
            json.dumps(self.policy.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]

    def build_report(self, *, score_shift_applied: NumberLike | None = None) -> ReplayReport:
        elapsed = (time.perf_counter() - self._started_at) * 1000.0
        decisions = tuple(self._decisions)
        first_window = decisions[0].window_index if decisions else None
        first_seq = decisions[0].seq if decisions else None
        if decisions:
            final_action = ACTION_ROLLBACK
        elif self._windows:
            final_action = self._windows[-1].action
        else:
            final_action = "CONTINUE"
        calibration_dict = (
            self.calibration.to_dict()
            if self.calibration is not None
            else fit_shift_invariant_cuped([]).to_dict()
        )
        notes: list[str] = []
        if self._dropped_windows:
            notes.append(f"retained_window_ring_capped_at_{MAX_RETAINED_WINDOWS};dropped={self._dropped_windows}")
        if self._open_window_evictions:
            notes.append(f"open_window_lru_early_flushes={self._open_window_evictions}")
        if self.governor.evicted_lane_count:
            notes.append(f"tracked_lane_lru_evictions={self.governor.evicted_lane_count}")
        if self._total_records == 0:
            notes.append("empty_replay_stream")
        return ReplayReport(
            layer_id=self.layer_id,
            experiment_id=self.experiment_id,
            total_records=self._total_records,
            window_count=len(self._windows) + self._dropped_windows + len(self._buckets),
            lane_count=len(self.governor.states) + self.governor.evicted_lane_count,
            tracked_lane_count=len(self.governor.states),
            evicted_lane_count=self.governor.evicted_lane_count,
            total_exposures=self._total_exposures,
            total_deals=self._total_deals,
            total_noshows=self._total_noshows,
            calibration=calibration_dict,
            windows=tuple(self._windows),
            lane_states=self.governor.all_states(),
            rollback_decisions=decisions,
            final_action=final_action,
            should_rollback=bool(decisions),
            first_rollback_window=first_window,
            first_rollback_seq=first_seq,
            exact_ratio_guards_triggered=self._exact_guard_hits,
            score_shift_applied=score_shift_applied,
            memory_budget_bytes=self.policy.memory_budget_bytes,
            elapsed_ms=elapsed,
            notes=tuple(notes),
        )


def math_is_finite(value: float) -> bool:
    import math

    return math.isfinite(value)


def replay_quotes(
    quotes: Iterable[Any],
    *,
    pre_history: Sequence[Any] | None = None,
    policy: ReplayTimingPolicy | dict[str, Any] | None = None,
    layer_id: str = "layer_quote_pricing",
    experiment_id: str = "exp_dynamic_surge_bid",
    experiment_start_ts: int = 0,
    arm_roles: Mapping[str, str] | None = None,
    rollback_sink: RollbackSink | None = None,
    strict_temporal_guard: bool = False,
    score_shift_applied: NumberLike | None = None,
) -> ReplayReport:
    """函数式流式回放入口：消费报价流并返回紧凑 :class:`ReplayReport`。"""
    replayer = GuardrailReplayer(
        policy,
        layer_id=layer_id,
        experiment_id=experiment_id,
        experiment_start_ts=experiment_start_ts,
        arm_roles=arm_roles,
        rollback_sink=rollback_sink,
    )
    return replayer.run(
        quotes,
        pre_history=pre_history,
        strict_temporal_guard=strict_temporal_guard,
        score_shift_applied=score_shift_applied,
    )


# 常见别名，便于不同测试/调用习惯导入
ReplayEngine = GuardrailReplayer
GuardrailReplayEngine = GuardrailReplayer
GuardrailReplay = GuardrailReplayer
ReplayRunner = GuardrailReplayer
run_replay = replay_quotes
replay_guardrail = replay_quotes
replay_guardrail_quotes = replay_quotes
run_guardrail_replay = replay_quotes
stream_guardrail_replay = replay_quotes
