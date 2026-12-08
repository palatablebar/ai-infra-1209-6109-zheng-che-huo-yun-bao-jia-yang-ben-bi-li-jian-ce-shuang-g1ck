"""报价护栏流式回放的公开数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.ab_wal_store import FreightABError
from .exact_ratios import NumberLike

# 回放裁决动作词汇表
ACTION_CONTINUE = "CONTINUE"          # 证据不足/健康：继续试跑放量
ACTION_WATCH = "WATCH"                # 首次/孤立异常：观察，不回切
ACTION_ARMED = "ARMED"                # 连续异常累积：进入待回切
ACTION_ROLLBACK = "ROLLBACK"          # 护栏判定回切时机到达，签发回切
ACTION_ALREADY_ROLLED_BACK = "ALREADY_ROLLED_BACK"

PHASE_TRIAL = "TRIAL"
PHASE_WATCH = "WATCH"
PHASE_ARMED = "ARMED"
PHASE_ROLLED_BACK = "ROLLED_BACK"
PHASE_COOLDOWN = "COOLDOWN"

DEFAULT_REMOTE_LANE_PREFIXES: tuple[str, ...] = ("REMOTE", "NEW", "RX-", "R-", "偏远")


class ReplayPolicyError(FreightABError):
    """回放策略参数非法。"""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, error_code="ERR_INVALID_PAYLOAD", status_code=400)


@dataclass(frozen=True)
class ReplayTimingPolicy:
    """护栏决定“何时回切”的时序/ hysteresis 策略。

    阈值语义与 :class:`freight_bid_ab.noshow_guardrail.contracts.GuardrailPolicy`
    对齐，但所有比例阈值以十进制精确分数参与裁决，避免极端分值/边界精度漏判。
    """

    window_size: int = 1000
    min_window_exposures: int = 20
    max_noshow_rate_delta: float = 0.015
    max_noshow_rate_absolute: float = 0.085
    min_deal_rate_delta: float = -0.02
    z_threshold: float = 1.96
    consecutive_breach_windows: int = 2
    remote_lane_min_exposures: int = 60
    remote_grace_windows: int = 1
    remote_lane_prefixes: tuple[str, ...] = DEFAULT_REMOTE_LANE_PREFIXES
    severe_absolute_multiplier: float = 2.0
    severe_delta_multiplier: float = 3.0
    cooldown_windows: int = 1
    max_tracked_lanes: int = 4096
    max_open_windows: int = 512
    use_score_weighted_ratio: bool = True
    memory_budget_bytes: int = 8 * 1024 * 1024
    cuped_enabled: bool = True

    def __post_init__(self) -> None:
        if self.window_size < 1:
            raise ReplayPolicyError("window_size must be >= 1")
        if self.min_window_exposures < 1:
            raise ReplayPolicyError("min_window_exposures must be >= 1")
        if self.consecutive_breach_windows < 1:
            raise ReplayPolicyError("consecutive_breach_windows must be >= 1")
        if self.remote_grace_windows < 0:
            raise ReplayPolicyError("remote_grace_windows must be >= 0")
        if self.max_tracked_lanes < 1:
            raise ReplayPolicyError("max_tracked_lanes must be >= 1")
        if self.max_open_windows < 1:
            raise ReplayPolicyError("max_open_windows must be >= 1")
        if self.memory_budget_bytes <= 0:
            raise ReplayPolicyError("memory_budget_bytes must be positive")
        if not (0.0 < self.max_noshow_rate_absolute < 1.0):
            raise ReplayPolicyError("max_noshow_rate_absolute must be in (0, 1)")

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ReplayTimingPolicy":
        data = data or {}
        prefixes = data.get("remote_lane_prefixes")
        if isinstance(prefixes, str):
            prefixes = (prefixes,)
        elif prefixes is not None:
            prefixes = tuple(str(p) for p in prefixes)
        return cls(
            window_size=int(data.get("window_size", 1000)),
            min_window_exposures=int(data.get("min_window_exposures", 20)),
            max_noshow_rate_delta=float(data.get("max_noshow_rate_delta", 0.015)),
            max_noshow_rate_absolute=float(data.get("max_noshow_rate_absolute", 0.085)),
            min_deal_rate_delta=float(data.get("min_deal_rate_delta", -0.02)),
            z_threshold=float(data.get("z_threshold", 1.96)),
            consecutive_breach_windows=int(data.get("consecutive_breach_windows", 2)),
            remote_lane_min_exposures=int(data.get("remote_lane_min_exposures", 60)),
            remote_grace_windows=int(data.get("remote_grace_windows", 1)),
            remote_lane_prefixes=prefixes or DEFAULT_REMOTE_LANE_PREFIXES,
            severe_absolute_multiplier=float(data.get("severe_absolute_multiplier", 2.0)),
            severe_delta_multiplier=float(data.get("severe_delta_multiplier", 3.0)),
            cooldown_windows=int(data.get("cooldown_windows", 1)),
            max_tracked_lanes=int(data.get("max_tracked_lanes", 4096)),
            max_open_windows=int(data.get("max_open_windows", 512)),
            use_score_weighted_ratio=bool(data.get("use_score_weighted_ratio", True)),
            memory_budget_bytes=int(data.get("memory_budget_bytes", 8 * 1024 * 1024)),
            cuped_enabled=bool(data.get("cuped_enabled", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_size": self.window_size,
            "min_window_exposures": self.min_window_exposures,
            "max_noshow_rate_delta": self.max_noshow_rate_delta,
            "max_noshow_rate_absolute": self.max_noshow_rate_absolute,
            "min_deal_rate_delta": self.min_deal_rate_delta,
            "z_threshold": self.z_threshold,
            "consecutive_breach_windows": self.consecutive_breach_windows,
            "remote_lane_min_exposures": self.remote_lane_min_exposures,
            "remote_grace_windows": self.remote_grace_windows,
            "remote_lane_prefixes": list(self.remote_lane_prefixes),
            "severe_absolute_multiplier": self.severe_absolute_multiplier,
            "severe_delta_multiplier": self.severe_delta_multiplier,
            "cooldown_windows": self.cooldown_windows,
            "max_tracked_lanes": self.max_tracked_lanes,
            "max_open_windows": self.max_open_windows,
            "use_score_weighted_ratio": self.use_score_weighted_ratio,
            "memory_budget_bytes": self.memory_budget_bytes,
            "cuped_enabled": self.cuped_enabled,
        }


# 输入记录字段别名：兼容报价回放流水里不同的命名习惯
_QUOTE_ID_KEYS = ("quote_id", "request_id", "id", "ticket_id")
_LANE_KEYS = ("lane_id", "lane", "od", "lane_key")
_ARM_KEYS = ("arm", "group", "treatment", "experiment_id", "variant", "bucket_arm")
_SEQ_KEYS = ("seq", "index", "idx", "order", "sequence")
_TS_KEYS = ("recorded_ts", "ts", "timestamp", "event_ts", "created_at_unix")
_EXPOSED_KEYS = ("exposed", "exposure", "exposures", "exp_cnt", "impressions")
_ACCEPTED_KEYS = ("accepted", "accept", "deals", "deal", "accepted_count", "deal_count", "orders")
_NOSHOW_KEYS = ("noshow", "noshow_count", "noshows", "no_show", "no_shows", "empty_runs", "deadhead")
_SCORE_KEYS = (
    "payout_score",
    "payout",
    "claim_score",
    "claim_amount_score",
    "score",
    "historical_score",
    "history_score",
    "pre_noshow_score",
    "赔付分",
)
_COVARIATE_KEYS = ("pre_covariate", "covariate", "pre_rate", "pre_noshow_rate")
_WINDOW_KEYS = ("window_index", "window", "window_id", "batch_index", "batch")


@dataclass(frozen=True, slots=True)
class ReplayQuote:
    """单条报价回放记录（十万条流水逐条流式消费，不保留整表）。"""

    quote_id: str
    lane_id: str
    arm: str
    seq: int = 0
    recorded_ts: int = 0
    exposed: int = 1
    accepted: int = 0
    noshow: int = 0
    payout_score: NumberLike = 0
    pre_covariate: float | None = None
    window_index: int | None = None
    is_remote_new: bool | None = None

    @staticmethod
    def _first(data: dict[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
        for key in keys:
            if key in data and data[key] is not None:
                return data[key]
        return default

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, default_arm: str = "treatment") -> "ReplayQuote":
        if not isinstance(data, dict):
            raise ReplayPolicyError(f"quote record must be an object, got {type(data)!r}")
        quote_id = str(cls._first(data, _QUOTE_ID_KEYS, f"Q-{id(data)}"))
        lane_id = str(cls._first(data, _LANE_KEYS, "UNKNOWN_LANE"))
        arm = str(cls._first(data, _ARM_KEYS, default_arm))
        exposed = int(cls._first(data, _EXPOSED_KEYS, 1) or 0)
        accepted = int(cls._first(data, _ACCEPTED_KEYS, 0) or 0)
        noshow = int(cls._first(data, _NOSHOW_KEYS, 0) or 0)
        # 计数合法性与现有护栏保持一致：截断到合法区间
        exposed = max(0, exposed)
        accepted = max(0, min(exposed, accepted)) if exposed > 0 else 0
        noshow = max(0, min(accepted, noshow)) if accepted > 0 else 0

        score_raw = cls._first(data, _SCORE_KEYS, 0)
        cov_raw = cls._first(data, _COVARIATE_KEYS, None)
        window_raw = cls._first(data, _WINDOW_KEYS, None)
        remote_raw = data.get("is_remote_new", data.get("remote_new", None))
        if isinstance(score_raw, bool) or not isinstance(score_raw, (int, float, str)):
            score_value: NumberLike = 0
        else:
            score_value = score_raw
        return cls(
            quote_id=quote_id,
            lane_id=lane_id,
            arm=arm,
            seq=int(cls._first(data, _SEQ_KEYS, 0) or 0),
            recorded_ts=int(cls._first(data, _TS_KEYS, 0) or 0),
            exposed=exposed,
            accepted=accepted,
            noshow=noshow,
            payout_score=score_value,
            pre_covariate=(float(cov_raw) if cov_raw is not None else None),
            window_index=(int(window_raw) if window_raw is not None else None),
            is_remote_new=(bool(remote_raw) if remote_raw is not None else None),
        )


@dataclass(frozen=True, slots=True)
class WindowEvidence:
    """一个回放窗口（固定条数或显式批次）的精确计数证据与护栏裁决。"""

    window_index: int
    lane_id: str
    start_seq: int
    end_seq: int
    record_count: int
    exposures: int
    deals: int
    noshows: int
    control_exposures: int
    control_deals: int
    control_noshows: int
    treatment_exposures: int
    treatment_deals: int
    treatment_noshows: int
    noshow_rate: float
    control_noshow_rate: float
    treatment_noshow_rate: float
    noshow_rate_delta_exact: str
    noshow_rate_delta: float
    deal_rate_delta: float
    z_score: float
    cuped_delta: float
    score_weighted_ratio: float
    score_weighted_anomaly: bool
    breach_reasons: tuple[str, ...]
    is_remote_new: bool
    sufficient: bool
    severity: str
    governor_phase_before: str
    governor_phase_after: str
    consecutive_breach_windows: int
    required_streak: int
    action: str
    action_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_index": self.window_index,
            "lane_id": self.lane_id,
            "start_seq": self.start_seq,
            "end_seq": self.end_seq,
            "record_count": self.record_count,
            "exposures": self.exposures,
            "deals": self.deals,
            "noshows": self.noshows,
            "control": {
                "exposures": self.control_exposures,
                "deals": self.control_deals,
                "noshows": self.control_noshows,
                "noshow_rate": round(self.control_noshow_rate, 8),
            },
            "treatment": {
                "exposures": self.treatment_exposures,
                "deals": self.treatment_deals,
                "noshows": self.treatment_noshows,
                "noshow_rate": round(self.treatment_noshow_rate, 8),
            },
            "noshow_rate": round(self.noshow_rate, 8),
            "noshow_rate_delta_exact": self.noshow_rate_delta_exact,
            "noshow_rate_delta": round(self.noshow_rate_delta, 8),
            "deal_rate_delta": round(self.deal_rate_delta, 8),
            "z_score": round(self.z_score, 6),
            "cuped_delta": round(self.cuped_delta, 8),
            "score_weighted_ratio": round(self.score_weighted_ratio, 12),
            "score_weighted_anomaly": self.score_weighted_anomaly,
            "breach_reasons": list(self.breach_reasons),
            "is_remote_new": self.is_remote_new,
            "sufficient": self.sufficient,
            "severity": self.severity,
            "governor_phase_before": self.governor_phase_before,
            "governor_phase_after": self.governor_phase_after,
            "consecutive_breach_windows": self.consecutive_breach_windows,
            "required_streak": self.required_streak,
            "action": self.action,
            "action_reason": self.action_reason,
        }


@dataclass(slots=True)
class LaneRollbackState:
    """单条线路的时序护栏状态（slots 紧凑结构，支撑十万级流水下的有界线路表）。"""

    lane_id: str
    phase: str = PHASE_TRIAL
    consecutive_breach_windows: int = 0
    windows_seen: int = 0
    breach_windows: int = 0
    isolated_noshow_events: int = 0
    total_exposures: int = 0
    total_deals: int = 0
    total_noshows: int = 0
    is_remote_new: bool = False
    rollback_window: int | None = None
    rollback_seq: int | None = None
    last_action: str = ACTION_CONTINUE
    last_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "phase": self.phase,
            "consecutive_breach_windows": self.consecutive_breach_windows,
            "windows_seen": self.windows_seen,
            "breach_windows": self.breach_windows,
            "isolated_noshow_events": self.isolated_noshow_events,
            "total_exposures": self.total_exposures,
            "total_deals": self.total_deals,
            "total_noshows": self.total_noshows,
            "is_remote_new": self.is_remote_new,
            "rollback_window": self.rollback_window,
            "rollback_seq": self.rollback_seq,
            "last_action": self.last_action,
            "last_reason": self.last_reason,
        }


@dataclass(frozen=True, slots=True)
class RollbackDecision:
    """护栏在回放中判定“此刻应当回切”的裁决凭证雏形。"""

    decision_id: str
    lane_id: str
    window_index: int
    seq: int
    action: str
    reason: str
    evidence: dict[str, Any]
    policy_fingerprint: str
    created_order: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "lane_id": self.lane_id,
            "window_index": self.window_index,
            "seq": self.seq,
            "action": self.action,
            "reason": self.reason,
            "evidence": dict(self.evidence),
            "policy_fingerprint": self.policy_fingerprint,
            "created_order": self.created_order,
        }


@dataclass(frozen=True)
class ReplayReport:
    """十万条报价流式回放的紧凑结果（不含逐条记录）。"""

    layer_id: str
    experiment_id: str
    total_records: int
    window_count: int
    lane_count: int
    tracked_lane_count: int
    evicted_lane_count: int
    total_exposures: int
    total_deals: int
    total_noshows: int
    calibration: dict[str, Any]
    windows: tuple[WindowEvidence, ...]
    lane_states: tuple[LaneRollbackState, ...]
    rollback_decisions: tuple[RollbackDecision, ...]
    final_action: str
    should_rollback: bool
    first_rollback_window: int | None
    first_rollback_seq: int | None
    exact_ratio_guards_triggered: int
    score_shift_applied: int | float | str | None
    memory_budget_bytes: int
    estimated_engine_peak_bytes: int | None = None
    elapsed_ms: float = 0.0
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "total_records": self.total_records,
            "window_count": self.window_count,
            "lane_count": self.lane_count,
            "tracked_lane_count": self.tracked_lane_count,
            "evicted_lane_count": self.evicted_lane_count,
            "total_exposures": self.total_exposures,
            "total_deals": self.total_deals,
            "total_noshows": self.total_noshows,
            "calibration": dict(self.calibration),
            "windows": [w.to_dict() for w in self.windows],
            "lane_states": [lane.to_dict() for lane in self.lane_states],
            "rollback_decisions": [d.to_dict() for d in self.rollback_decisions],
            "final_action": self.final_action,
            "should_rollback": self.should_rollback,
            "first_rollback_window": self.first_rollback_window,
            "first_rollback_seq": self.first_rollback_seq,
            "exact_ratio_guards_triggered": self.exact_ratio_guards_triggered,
            "score_shift_applied": self.score_shift_applied,
            "memory_budget_bytes": self.memory_budget_bytes,
            "estimated_engine_peak_bytes": self.estimated_engine_peak_bytes,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "notes": list(self.notes),
        }
