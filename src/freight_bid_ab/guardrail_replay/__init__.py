"""报价护栏流式回放子包：平移不变校准、精确比例裁决、时序回切与版本凭证绑定。

公开入口：

* :func:`replay_quotes` / :class:`GuardrailReplayer` —— 十万条报价流式回放；
* :class:`ReplayTimingPolicy` / :class:`RollbackTimingGovernor` —— 护栏决定何时回切；
* :class:`ExactRatio` / :func:`ratio_meets_threshold` /
  :func:`exact_sample_ratio_anomaly` —— 极端分值下的无损比例判定；
* :class:`ShiftInvariantCalibration` —— 历史赔付分整体抬高也不漂移的 CUPED 校准；
* :class:`ConcurrentRollbackCoordinator` / :class:`RollbackCredential` /
  :func:`verify_voucher_binding` —— 并发切版时凭证与实际生效版本对齐；
* :class:`GuardrailReplayService` —— 服务门面。
"""

from .calibration import ShiftInvariantCalibration, fit_shift_invariant_cuped
from .contracts import (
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
from .credential import (
    ConcurrentRollbackCoordinator,
    RollbackCredential,
    verify_voucher_binding,
)
from .engine import (
    GuardrailReplayer,
    ReplayEngine,
    ReplayRunner,
    GuardrailReplayEngine,
    GuardrailReplay,
    replay_quotes,
    replay_guardrail,
    replay_guardrail_quotes,
    run_guardrail_replay,
    run_replay,
    resolve_arm_role,
)
from .exact_ratios import (
    ExactRatio,
    ExactWeightedRatioAccumulator,
    exact_sample_ratio_anomaly,
    ratio_delta_exceeds,
    ratio_meets_threshold,
    threshold_fraction,
    to_exact,
)
from .governor import RollbackTimingGovernor, WindowSignal
from .service import GuardrailReplayService

__all__ = [
    # 校准
    "ShiftInvariantCalibration",
    "fit_shift_invariant_cuped",
    # 契约
    "ReplayTimingPolicy",
    "ReplayQuote",
    "WindowEvidence",
    "LaneRollbackState",
    "RollbackDecision",
    "ReplayReport",
    "WindowSignal",
    # 动作常量
    "ACTION_CONTINUE",
    "ACTION_WATCH",
    "ACTION_ARMED",
    "ACTION_ROLLBACK",
    # 精确比例
    "ExactRatio",
    "ExactWeightedRatioAccumulator",
    "exact_sample_ratio_anomaly",
    "ratio_meets_threshold",
    "ratio_delta_exceeds",
    "threshold_fraction",
    "to_exact",
    # 时序治理
    "RollbackTimingGovernor",
    # 引擎/服务
    "GuardrailReplayer",
    "ReplayEngine",
    "GuardrailReplayEngine",
    "GuardrailReplay",
    "ReplayRunner",
    "replay_quotes",
    "replay_guardrail",
    "replay_guardrail_quotes",
    "run_guardrail_replay",
    "run_replay",
    "resolve_arm_role",
    "GuardrailReplayService",
    # 并发凭证
    "ConcurrentRollbackCoordinator",
    "RollbackCredential",
    "verify_voucher_binding",
]
