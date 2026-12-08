"""爽约率护栏与前测 CUPED 统计服务门面。"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from .contracts import (
    CupedEstimate,
    ExposureOutcome,
    GuardrailEvaluation,
    GuardrailPolicy,
    PrePeriodRecord,
    WelfordStats,
)
from .guardrail_eval import (
    WelfordAccumulator,
    evaluate_guardrail_pair,
    fit_pre_experiment_cuped,
)


class NoshowGuardrailService:
    """对外提供干线货运爽约率护栏、报价成交率对比与 Welford/CUPED 稳健统计接口。"""

    def __init__(self, policy: GuardrailPolicy | None = None) -> None:
        self.policy = policy or GuardrailPolicy()

    def compute_welford_stats(self, values: Iterable[float]) -> WelfordStats:
        acc = WelfordAccumulator()
        acc.update_many(values)
        return acc.summarize()

    def fit_cuped(
        self,
        pre_history: Sequence[PrePeriodRecord | dict[str, Any]],
        experiment_start_ts: int,
        strict_temporal_guard: bool = True,
    ) -> CupedEstimate:
        records = [
            rec if isinstance(rec, PrePeriodRecord) else PrePeriodRecord.from_dict(rec)
            for rec in pre_history
        ]
        return fit_pre_experiment_cuped(
            pre_history=records,
            experiment_start_ts=experiment_start_ts,
            strict_temporal_guard=strict_temporal_guard,
        )

    def evaluate(
        self,
        layer_id: str,
        experiment_id: str,
        experiment_start_ts: int,
        pre_history: Sequence[PrePeriodRecord | dict[str, Any]],
        control_samples: Sequence[ExposureOutcome | dict[str, Any]],
        treatment_samples: Sequence[ExposureOutcome | dict[str, Any]],
        policy_override: GuardrailPolicy | dict[str, Any] | None = None,
        strict_temporal_guard: bool = True,
    ) -> GuardrailEvaluation:
        if isinstance(policy_override, GuardrailPolicy):
            active_policy = policy_override
        elif isinstance(policy_override, dict):
            active_policy = GuardrailPolicy.from_dict(policy_override)
        else:
            active_policy = self.policy

        pre_records = [
            rec if isinstance(rec, PrePeriodRecord) else PrePeriodRecord.from_dict(rec)
            for rec in pre_history
        ]
        ctrl = [
            item if isinstance(item, ExposureOutcome) else ExposureOutcome.from_dict(item)
            for item in control_samples
        ]
        trt = [
            item if isinstance(item, ExposureOutcome) else ExposureOutcome.from_dict(item)
            for item in treatment_samples
        ]
        return evaluate_guardrail_pair(
            layer_id=layer_id,
            experiment_id=experiment_id,
            experiment_start_ts=experiment_start_ts,
            pre_history=pre_records,
            control_samples=ctrl,
            treatment_samples=trt,
            policy=active_policy,
            strict_temporal_guard=strict_temporal_guard,
        )

    def replay(
        self,
        quotes: Iterable[Any],
        *,
        pre_history: Sequence[PrePeriodRecord | dict[str, Any]] | None = None,
        layer_id: str = "layer_quote_pricing",
        experiment_id: str = "exp_dynamic_surge_bid",
        experiment_start_ts: int = 0,
        replay_policy: Any | dict[str, Any] | None = None,
        arm_roles: dict[str, str] | None = None,
        strict_temporal_guard: bool = False,
        score_shift_applied: Any = None,
    ) -> Any:
        """流式回放十万条报价，返回平移不变校准、精确比例裁决与时序回切报告。

        实现委托给 :mod:`freight_bid_ab.guardrail_replay`；``replay_policy`` 为
        :class:`ReplayTimingPolicy` 或其字典形态（含护栏阈值与回切时序参数）。
        """
        from ..guardrail_replay.service import GuardrailReplayService

        replay_svc = GuardrailReplayService(policy=replay_policy)
        return replay_svc.replay(
            quotes,
            pre_history=pre_history,
            layer_id=layer_id,
            experiment_id=experiment_id,
            experiment_start_ts=experiment_start_ts,
            arm_roles=arm_roles,
            strict_temporal_guard=strict_temporal_guard,
            score_shift_applied=score_shift_applied,
        )
