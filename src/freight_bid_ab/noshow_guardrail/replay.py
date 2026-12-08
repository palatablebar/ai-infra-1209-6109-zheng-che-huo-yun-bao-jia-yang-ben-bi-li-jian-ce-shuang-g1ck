"""``noshow_guardrail.replay`` 兼容入口。

回放引擎的规范实现位于 :mod:`freight_bid_ab.guardrail_replay`；本模块把同一套
流式回放、时序回切与精确比例 API 重新导出到护栏子包名下，便于
``from freight_bid_ab.noshow_guardrail.replay import ...`` 风格的调用。
"""

from __future__ import annotations

from ..guardrail_replay.calibration import ShiftInvariantCalibration, fit_shift_invariant_cuped
from ..guardrail_replay.contracts import (
    ACTION_ARMED,
    ACTION_CONTINUE,
    ACTION_ROLLBACK,
    ACTION_WATCH,
    LaneRollbackState,
    ReplayQuote,
    ReplayReport,
    ReplayTimingPolicy,
    RollbackDecision,
    WindowEvidence,
)
from ..guardrail_replay.credential import (
    ConcurrentRollbackCoordinator,
    RollbackCredential,
    verify_voucher_binding,
)
from ..guardrail_replay.engine import (
    GuardrailReplayer,
    GuardrailReplayEngine,
    GuardrailReplay,
    ReplayEngine,
    ReplayRunner,
    replay_guardrail,
    replay_guardrail_quotes,
    replay_quotes,
    resolve_arm_role,
    run_guardrail_replay,
    run_replay,
)
from ..guardrail_replay.exact_ratios import (
    ExactRatio,
    ExactWeightedRatioAccumulator,
    exact_sample_ratio_anomaly,
    ratio_delta_exceeds,
    ratio_meets_threshold,
    threshold_fraction,
    to_exact,
)
from ..guardrail_replay.governor import RollbackTimingGovernor, WindowSignal
from ..guardrail_replay.service import GuardrailReplayService

__all__ = [
    "ShiftInvariantCalibration",
    "fit_shift_invariant_cuped",
    "ReplayTimingPolicy",
    "ReplayQuote",
    "WindowEvidence",
    "LaneRollbackState",
    "RollbackDecision",
    "ReplayReport",
    "WindowSignal",
    "ACTION_CONTINUE",
    "ACTION_WATCH",
    "ACTION_ARMED",
    "ACTION_ROLLBACK",
    "ExactRatio",
    "ExactWeightedRatioAccumulator",
    "exact_sample_ratio_anomaly",
    "ratio_meets_threshold",
    "ratio_delta_exceeds",
    "threshold_fraction",
    "to_exact",
    "RollbackTimingGovernor",
    "GuardrailReplayer",
    "ReplayEngine",
    "GuardrailReplayEngine",
    "ReplayRunner",
    "replay_quotes",
    "replay_guardrail",
    "run_replay",
    "resolve_arm_role",
    "GuardrailReplayService",
    "ConcurrentRollbackCoordinator",
    "RollbackCredential",
    "verify_voucher_binding",
]
