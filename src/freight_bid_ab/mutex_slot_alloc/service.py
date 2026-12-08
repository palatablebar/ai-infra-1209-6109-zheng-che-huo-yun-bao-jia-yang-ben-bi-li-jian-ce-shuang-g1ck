"""互斥域槽位分配与摘要感知缓存管理服务门面。"""

from __future__ import annotations

from typing import Sequence

from .contracts import (
    TOTAL_BUCKETS,
    BucketSlot,
    DomainSlotPlan,
    ExperimentWeight,
)
from .slot_allocator import (
    allocate_mutex_slots,
    locate_slot_for_bucket,
    verify_plan_invariants,
)


class MutexSlotAllocatorService:
    """管理各实验层互斥域 10,000 桶槽位计划，并在 routing_digest 变化时立即失效缓存。"""

    def __init__(self, total_buckets: int = TOTAL_BUCKETS) -> None:
        self.total_buckets = total_buckets
        self._cached_digest: str = ""
        self._plans: dict[str, DomainSlotPlan] = {}
        self.invalidation_count: int = 0

    @property
    def cached_digest(self) -> str:
        return self._cached_digest

    @property
    def cached_layer_ids(self) -> list[str]:
        return sorted(self._plans.keys())

    def invalidate_on_digest_change(self, new_digest: str) -> bool:
        """当路由摘要变化时清空所有互斥槽位缓存，防止陈旧权重继续服务流量。"""
        if new_digest != self._cached_digest:
            self._plans.clear()
            self._cached_digest = new_digest
            self.invalidation_count += 1
            return True
        return False

    def build_plan(
        self,
        domain_id: str,
        layer_id: str,
        weights: Sequence[ExperimentWeight],
        routing_digest: str = "",
    ) -> DomainSlotPlan:
        if routing_digest and routing_digest != self._cached_digest:
            self.invalidate_on_digest_change(routing_digest)
        plan = allocate_mutex_slots(
            domain_id=domain_id,
            layer_id=layer_id,
            weights=weights,
            routing_digest=routing_digest or self._cached_digest,
            total_buckets=self.total_buckets,
        )
        self._plans[layer_id] = plan
        return plan

    def get_or_build_plan(
        self,
        domain_id: str,
        layer_id: str,
        weights: Sequence[ExperimentWeight],
        routing_digest: str,
    ) -> DomainSlotPlan:
        if routing_digest != self._cached_digest:
            self.invalidate_on_digest_change(routing_digest)
        cached = self._plans.get(layer_id)
        if cached is not None and cached.routing_digest == routing_digest:
            return cached
        return self.build_plan(
            domain_id=domain_id,
            layer_id=layer_id,
            weights=weights,
            routing_digest=routing_digest,
        )

    def resolve_bucket(self, plan: DomainSlotPlan, bucket_id: int) -> BucketSlot:
        return locate_slot_for_bucket(plan, bucket_id)

    def audit_plan(self, plan: DomainSlotPlan) -> dict[str, bool | int]:
        return verify_plan_invariants(plan)
