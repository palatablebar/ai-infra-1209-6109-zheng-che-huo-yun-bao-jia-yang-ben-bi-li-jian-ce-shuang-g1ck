"""回切时机裁决器：把“偶发爽约”与“持续飙升”分开，由护栏决定何时回切。

状态机（按线路）::

    TRIAL ──健康/样本不足──> TRIAL（继续试跑放量）
    TRIAL ──首次普通异常──> WATCH（观察，不中断试跑）
    WATCH ──连续异常──> ARMED（累积确认中）
    ARMED ──达到连续窗口阈值（偏远新线含额外宽限）──> ROLLBACK（签发回切）
    任意阶段 ──严重飙升（极端比例/超大增量）──> ROLLBACK（立即回切）
    ROLLBACK ──reset/recover──> TRIAL

健康窗口会清零连续异常计数，因此偏远新线上零星、孤立的爽约不会触发回切；
只有跨窗口持续的证据或严重爆发才会让护栏在“正确的那个窗口”签发回切。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

from .contracts import (
    ACTION_ALREADY_ROLLED_BACK,
    ACTION_ARMED,
    ACTION_CONTINUE,
    ACTION_ROLLBACK,
    ACTION_WATCH,
    PHASE_ARMED,
    PHASE_ROLLED_BACK,
    PHASE_TRIAL,
    PHASE_WATCH,
    LaneRollbackState,
    ReplayTimingPolicy,
)


@dataclass(frozen=True)
class WindowSignal:
    """裁决一个窗口所需的最小信号（由引擎用精确比例计算后喂入）。"""

    lane_id: str
    window_index: int
    exposures: int
    deals: int
    noshows: int
    sufficient: bool
    breach: bool
    severe: bool
    is_remote_new: bool
    isolated_noshows: int = 0
    seq: int = 0
    reason_detail: str = ""


class RollbackTimingGovernor:
    """按线路维护 hysteresis 状态，并输出窗口级动作。"""

    def __init__(self, policy: ReplayTimingPolicy | None = None) -> None:
        self.policy = policy or ReplayTimingPolicy()
        self._states: "OrderedDict[str, LaneRollbackState]" = OrderedDict()
        self.evicted_lane_count: int = 0

    # ---- 线路状态存储（有界 LRU，保证十万条流水下内存恒定） ----
    def get_state(self, lane_id: str, *, is_remote_new: bool | None = None) -> LaneRollbackState:
        state = self._states.get(lane_id)
        if state is None:
            state = LaneRollbackState(lane_id=lane_id)
            self._states[lane_id] = state
            self._evict_if_needed()
        else:
            self._states.move_to_end(lane_id)
        if is_remote_new is not None and is_remote_new and not state.is_remote_new:
            object.__setattr__(state, "is_remote_new", True)
        return state

    def _evict_if_needed(self) -> None:
        cap = self.policy.max_tracked_lanes
        while len(self._states) > cap:
            self._states.popitem(last=False)
            self.evicted_lane_count += 1

    @property
    def states(self) -> "OrderedDict[str, LaneRollbackState]":
        return self._states

    def all_states(self) -> tuple[LaneRollbackState, ...]:
        return tuple(self._states.values())

    def classify_remote(self, lane_id: str, explicit: bool | None, cumulative_exposures: int) -> bool:
        if explicit is not None:
            return bool(explicit)
        lowered = lane_id.lower()
        if any(prefix.lower() in lowered for prefix in self.policy.remote_lane_prefixes):
            return True
        # 样本量很小的新线也按偏远新线给予宽限
        return cumulative_exposures < self.policy.remote_lane_min_exposures

    def required_streak(self, is_remote: bool) -> int:
        base = self.policy.consecutive_breach_windows
        return base + (self.policy.remote_grace_windows if is_remote else 0)

    def reset_lane(self, lane_id: str) -> LaneRollbackState | None:
        """恢复/回切完成后重置线路时序状态（模拟 recovery 后重新试跑）。"""
        state = self._states.get(lane_id)
        if state is None:
            return None
        new_state = LaneRollbackState(
            lane_id=lane_id,
            phase=PHASE_TRIAL,
            is_remote_new=state.is_remote_new,
            total_exposures=state.total_exposures,
            total_deals=state.total_deals,
            total_noshows=state.total_noshows,
        )
        self._states[lane_id] = new_state
        return new_state

    def observe(self, signal: WindowSignal) -> tuple[str, str, LaneRollbackState, int]:
        """消费一个窗口信号，返回 ``(action, reason, state, required_streak)``。

        该方法是纯时序裁决：比例是否异常由引擎用精确算术判定后通过
        ``breach/severe`` 传入，本类只负责“何时回切”的状态机。
        """
        policy = self.policy
        state = self.get_state(signal.lane_id)
        state.windows_seen += 1
        state.total_exposures += max(0, signal.exposures)
        state.total_deals += max(0, signal.deals)
        state.total_noshows += max(0, signal.noshows)

        is_remote = self.classify_remote(
            signal.lane_id,
            signal.is_remote_new if signal.is_remote_new else None,
            state.total_exposures,
        )
        if is_remote:
            object.__setattr__(state, "is_remote_new", True)
        required = self.required_streak(is_remote)

        # 已签发回切：同一线路在重置前不重复回切（凭证与版本一一对应）
        if state.phase == PHASE_ROLLED_BACK:
            state.last_action = ACTION_ALREADY_ROLLED_BACK
            state.last_reason = "rollback_already_issued_wait_recover"
            return ACTION_ALREADY_ROLLED_BACK, state.last_reason, state, required

        # 样本不足：不累积异常 streak，继续试跑（新线冷启动保护）
        if not signal.sufficient:
            state.isolated_noshow_events += max(0, signal.isolated_noshows)
            state.last_action = ACTION_CONTINUE
            state.last_reason = "insufficient_window_sample_continue_trial"
            if state.phase != PHASE_WATCH and state.phase != PHASE_ARMED:
                state.phase = PHASE_TRIAL
            return ACTION_CONTINUE, state.last_reason, state, required

        if not signal.breach:
            # 健康窗口：连续异常链中断；窗口内零星爽约记为孤立事件
            state.isolated_noshow_events += max(0, signal.isolated_noshows)
            if state.consecutive_breach_windows > 0:
                state.last_reason = "healthy_window_reset_streak"
            else:
                state.last_reason = "healthy_window_continue_trial"
            state.consecutive_breach_windows = 0
            state.phase = PHASE_TRIAL
            state.last_action = ACTION_CONTINUE
            return ACTION_CONTINUE, state.last_reason, state, required

        # 异常窗口
        state.breach_windows += 1
        state.consecutive_breach_windows += 1
        detail = signal.reason_detail or "guardrail_breach"

        # 严重爆发：护栏立即决定回切，不等连续窗口
        if signal.severe:
            state.phase = PHASE_ROLLED_BACK
            state.rollback_window = signal.window_index
            state.rollback_seq = signal.seq
            state.last_action = ACTION_ROLLBACK
            state.last_reason = f"severe_breach_immediate_rollback:{detail}"
            return ACTION_ROLLBACK, state.last_reason, state, required

        if state.consecutive_breach_windows >= required:
            state.phase = PHASE_ROLLED_BACK
            state.rollback_window = signal.window_index
            state.rollback_seq = signal.seq
            state.last_action = ACTION_ROLLBACK
            state.last_reason = (
                f"consecutive_breach_confirmed:{state.consecutive_breach_windows}>={required}"
                + (f":remote_grace" if is_remote else "")
                + f":{detail}"
            )
            return ACTION_ROLLBACK, state.last_reason, state, required

        if state.consecutive_breach_windows == 1:
            state.phase = PHASE_WATCH
            state.last_action = ACTION_WATCH
            state.last_reason = f"first_breach_watch_no_immediate_rollback:{detail}"
        else:
            state.phase = PHASE_ARMED
            state.last_action = ACTION_ARMED
            state.last_reason = (
                f"consecutive_breach_pending:{state.consecutive_breach_windows}/{required}:{detail}"
            )
        return state.last_action, state.last_reason, state, required
