"""熔断状态机服务门面与跨三模块 routing_digest 失效广播协调器。"""

from __future__ import annotations

from typing import Any

from ..core.ab_wal_store import ABWalStore
from ..experiment_journal.contracts import BreakerVoucher
from ..experiment_journal.service import ExperimentJournalService
from ..mutex_slot_alloc.service import MutexSlotAllocatorService
from ..noshow_guardrail.contracts import GuardrailEvaluation
from ..ortho_layer_router.service import OrthoLayerRouterService
from ..srm_chi_detector.contracts import SRMResult
from .breaker_fsm import (
    build_breaker_status,
    evaluate_auto_trip_signals,
    execute_recover_transition,
    execute_trip_transition,
)
from .contracts import (
    AutoTripDecision,
    BreakerStatus,
    InvalidationBroadcastResult,
    RecoverCommand,
    TripCommand,
)


class BreakerStateControlService:
    """协调实验层乐观锁状态迁移，并将新版 routing_digest 广播至路由、槽位与台账三模块。"""

    def __init__(
        self,
        store: ABWalStore,
        router_service: OrthoLayerRouterService,
        allocator_service: MutexSlotAllocatorService,
        journal_service: ExperimentJournalService,
    ) -> None:
        self.store = store
        self.router_service = router_service
        self.allocator_service = allocator_service
        self.journal_service = journal_service

    def broadcast_digest_invalidation(self, new_digest: str) -> InvalidationBroadcastResult:
        """向正交路由器、互斥槽位分配器与审计台账同步广播 routing_digest 缓存失效。"""
        targets = (
            ("ortho_layer_router", self.router_service),
            ("mutex_slot_alloc", self.allocator_service),
            ("experiment_journal", self.journal_service),
        )
        invalidated: list[str] = []
        unchanged: list[str] = []
        for module_name, target in targets:
            changed = target.invalidate_on_digest_change(new_digest)
            if changed:
                invalidated.append(module_name)
            else:
                unchanged.append(module_name)
        return InvalidationBroadcastResult(
            routing_digest=new_digest,
            invalidated_modules=tuple(invalidated),
            unchanged_modules=tuple(unchanged),
        )

    def get_status(self, layer_id: str) -> BreakerStatus:
        row = self.store.get_layer(layer_id)
        _layers, digest = self.store.get_routing_view()
        return build_breaker_status(row, digest)

    def list_statuses(self) -> list[BreakerStatus]:
        # 原子视图：所有层行与 routing_digest 来自同一个已提交版本，
        # 并发切版时 /routes 展示的版本—摘要不会错位。
        layers, digest = self.store.get_routing_view()
        return [build_breaker_status(row, digest) for row in layers]

    def trip_layer(
        self,
        command: TripCommand,
        guardrail: GuardrailEvaluation | None = None,
        srm: SRMResult | None = None,
    ) -> tuple[BreakerVoucher, InvalidationBroadcastResult]:
        transition = execute_trip_transition(self.store, command)
        broadcast = self.broadcast_digest_invalidation(transition["routing_digest"])
        voucher = self.journal_service.create_and_record_voucher(
            layer_id=command.layer_id,
            action="TRIP",
            from_state=transition["from_state"],
            to_state=transition["to_state"],
            previous_version=transition["previous_version"],
            new_version=transition["new_version"],
            routing_digest=transition["routing_digest"],
            reason=command.reason,
            actor=command.actor,
            trigger_metrics=command.trigger_metrics,
            invalidated_modules=broadcast.invalidated_modules,
            guardrail=guardrail,
            srm=srm,
        )
        return voucher, broadcast

    def recover_layer(
        self,
        command: RecoverCommand,
    ) -> tuple[BreakerVoucher, InvalidationBroadcastResult]:
        transition = execute_recover_transition(self.store, command)
        broadcast = self.broadcast_digest_invalidation(transition["routing_digest"])
        voucher = self.journal_service.create_and_record_voucher(
            layer_id=command.layer_id,
            action="RECOVER",
            from_state=transition["from_state"],
            to_state=transition["to_state"],
            previous_version=transition["previous_version"],
            new_version=transition["new_version"],
            routing_digest=transition["routing_digest"],
            reason=command.reason,
            actor=command.actor,
            trigger_metrics={},
            invalidated_modules=broadcast.invalidated_modules,
        )
        return voucher, broadcast

    def update_layer_weights(
        self,
        layer_id: str,
        expected_version: int,
        experiments: list[dict[str, Any]],
        actor: str = "experiment_admin",
        reason: str = "traffic_rebalance",
    ) -> tuple[dict[str, Any], InvalidationBroadcastResult]:
        result = self.store.update_layer_experiments(
            layer_id=layer_id,
            expected_version=expected_version,
            experiments=experiments,
            actor=actor,
            reason=reason,
        )
        broadcast = self.broadcast_digest_invalidation(result["routing_digest"])
        return result, broadcast

    def evaluate_and_maybe_trip(
        self,
        layer_id: str,
        guardrail: GuardrailEvaluation | None = None,
        srm: SRMResult | None = None,
        actor: str = "auto_guardrail",
        auto_trip_on_noshow: bool = True,
        auto_trip_on_srm: bool = True,
    ) -> tuple[AutoTripDecision, BreakerVoucher | None, InvalidationBroadcastResult | None]:
        decision = evaluate_auto_trip_signals(
            guardrail=guardrail,
            srm=srm,
            auto_trip_on_noshow=auto_trip_on_noshow,
            auto_trip_on_srm=auto_trip_on_srm,
        )
        if not decision.should_trip:
            return decision, None, None
        current = self.store.get_layer(layer_id)
        if current["state"] == "TRIPPED":
            return decision, None, None
        cmd = TripCommand(
            layer_id=layer_id,
            expected_version=int(current["version"]),
            reason="; ".join(decision.reasons),
            actor=actor,
            tripped_experiments=decision.tripped_experiments,
            trigger_metrics=decision.trigger_metrics,
        )
        voucher, broadcast = self.trip_layer(cmd, guardrail=guardrail, srm=srm)
        return decision, voucher, broadcast
