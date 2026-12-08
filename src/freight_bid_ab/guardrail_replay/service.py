"""报价护栏流式回放服务门面。"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from .contracts import ReplayReport, ReplayTimingPolicy
from .credential import ConcurrentRollbackCoordinator, RollbackCredential, verify_voucher_binding
from .engine import GuardrailReplayer, replay_quotes


class GuardrailReplayService:
    """对外提供十万条报价流式回放、精确比例裁决、时序回切与凭证绑定能力。"""

    def __init__(self, policy: ReplayTimingPolicy | dict[str, Any] | None = None) -> None:
        if isinstance(policy, ReplayTimingPolicy):
            self.policy = policy
        elif isinstance(policy, dict):
            self.policy = ReplayTimingPolicy.from_dict(policy)
        else:
            self.policy = ReplayTimingPolicy()

    def replay(
        self,
        quotes: Iterable[Any],
        *,
        pre_history: Sequence[Any] | None = None,
        layer_id: str = "layer_quote_pricing",
        experiment_id: str = "exp_dynamic_surge_bid",
        experiment_start_ts: int = 0,
        policy_override: ReplayTimingPolicy | dict[str, Any] | None = None,
        arm_roles: dict[str, str] | None = None,
        strict_temporal_guard: bool = False,
        score_shift_applied: Any = None,
    ) -> ReplayReport:
        active_policy = self._resolve_policy(policy_override)
        return replay_quotes(
            quotes,
            pre_history=pre_history,
            policy=active_policy,
            layer_id=layer_id,
            experiment_id=experiment_id,
            experiment_start_ts=experiment_start_ts,
            arm_roles=arm_roles,
            strict_temporal_guard=strict_temporal_guard,
            score_shift_applied=score_shift_applied,
        )

    def replay_and_rollback(
        self,
        app: Any,
        quotes: Iterable[Any],
        *,
        layer_id: str,
        pre_history: Sequence[Any] | None = None,
        experiment_id: str = "exp_dynamic_surge_bid",
        experiment_start_ts: int = 0,
        policy_override: ReplayTimingPolicy | dict[str, Any] | None = None,
        actor: str = "guardrail_replay",
    ) -> tuple[ReplayReport, tuple[RollbackCredential, ...]]:
        """回放并把护栏签发的 ROLLBACK 决策兑现为版本绑定的熔断凭证。

        ``app`` 为 :class:`freight_bid_ab.server.FreightBidABApp`（或具备
        ``store``/``breaker`` 的兼容容器）。同一层的并发切版由协调器串行化。
        """
        active_policy = self._resolve_policy(policy_override)
        coordinator = ConcurrentRollbackCoordinator.from_app(app)
        sink = coordinator.make_sink(layer_id, actor=actor)
        report = replay_quotes(
            quotes,
            pre_history=pre_history,
            policy=active_policy,
            layer_id=layer_id,
            experiment_id=experiment_id,
            experiment_start_ts=experiment_start_ts,
            rollback_sink=sink,
        )
        # 熔断作用域是实验层：多条线路先后判定回切时，协调器保证该层只产生
        # 一张与实际生效版本绑定的凭证，后续裁决幂等复用同一张凭证。
        coordinator.verify_all()
        credentials = coordinator.credentials_for(layer_id)
        return report, credentials

    def create_coordinator(self, app: Any) -> ConcurrentRollbackCoordinator:
        return ConcurrentRollbackCoordinator.from_app(app)

    def verify_voucher(self, store: Any, voucher: Any) -> dict[str, Any]:
        return verify_voucher_binding(store, voucher)

    def _resolve_policy(
        self, override: ReplayTimingPolicy | dict[str, Any] | None
    ) -> ReplayTimingPolicy:
        if override is None:
            return self.policy
        if isinstance(override, ReplayTimingPolicy):
            return override
        return ReplayTimingPolicy.from_dict(override)
