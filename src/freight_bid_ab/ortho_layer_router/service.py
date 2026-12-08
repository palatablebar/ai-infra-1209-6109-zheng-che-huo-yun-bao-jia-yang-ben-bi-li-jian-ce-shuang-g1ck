"""多层正交实验路由公开服务门面与摘要感知拓扑缓存。"""

from __future__ import annotations

from typing import Any, Sequence

from ..lane_traffic_hasher.service import LaneTrafficHasherService
from ..mutex_slot_alloc.service import MutexSlotAllocatorService
from .contracts import LayerTopology, RouteRequest, RoutingDecisionTicket
from .layer_router import (
    detect_experiment_cycles,
    route_request_through_layers,
    validate_and_order_layers,
)


class OrthoLayerRouterService:
    """缓存通过环路校验的有序正交层拓扑，并响应 routing_digest 变更执行失效刷新。"""

    def __init__(
        self,
        hasher: LaneTrafficHasherService | None = None,
        allocator: MutexSlotAllocatorService | None = None,
    ) -> None:
        self.hasher = hasher or LaneTrafficHasherService()
        self.allocator = allocator or MutexSlotAllocatorService()
        self._cached_digest: str = ""
        self._ordered_layers: list[LayerTopology] = []
        self.invalidation_count: int = 0

    @property
    def cached_digest(self) -> str:
        return self._cached_digest

    @property
    def has_cached_topology(self) -> bool:
        return bool(self._ordered_layers)

    def invalidate_on_digest_change(self, new_digest: str) -> bool:
        """当实验层熔断或配置版本更新导致摘要变化时清空缓存拓扑。"""
        if new_digest != self._cached_digest:
            self._ordered_layers.clear()
            self._cached_digest = new_digest
            self.invalidation_count += 1
            return True
        return False

    def inspect_cycles(self, raw_layers: Sequence[dict[str, Any] | LayerTopology]) -> list[str] | None:
        topologies = [
            layer if isinstance(layer, LayerTopology) else LayerTopology.from_dict(layer)
            for layer in raw_layers
        ]
        return detect_experiment_cycles(topologies)

    def compile_topology(
        self,
        raw_layers: Sequence[dict[str, Any] | LayerTopology],
        routing_digest: str,
    ) -> list[LayerTopology]:
        if routing_digest != self._cached_digest:
            self.invalidate_on_digest_change(routing_digest)
        if self._ordered_layers and self._cached_digest == routing_digest:
            return list(self._ordered_layers)
        topologies = [
            layer if isinstance(layer, LayerTopology) else LayerTopology.from_dict(layer)
            for layer in raw_layers
        ]
        ordered = validate_and_order_layers(topologies)
        self._ordered_layers = ordered
        self._cached_digest = routing_digest
        return list(ordered)

    def route(
        self,
        request: RouteRequest,
        raw_layers: Sequence[dict[str, Any] | LayerTopology],
        routing_digest: str,
    ) -> RoutingDecisionTicket:
        ordered = self.compile_topology(raw_layers, routing_digest)
        return route_request_through_layers(
            request=request,
            ordered_layers=ordered,
            routing_digest=routing_digest,
            hasher=self.hasher,
            allocator=self.allocator,
        )
