"""多层正交路由与实验依赖校验公开数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.ab_wal_store import FreightABError


class CyclicDependencyError(FreightABError):
    """实验前置依赖图存在环路时抛出的异常，附带显式环路径。"""

    def __init__(self, cycle_path: list[str]) -> None:
        self.cycle_path = list(cycle_path)
        rendered = " -> ".join(self.cycle_path)
        super().__init__(
            message=f"Cyclic experiment prerequisite dependency detected: {rendered}",
            error_code="ERR_CYCLIC_DEPENDENCY",
            status_code=422,
            details={"cycle_path": self.cycle_path},
        )


@dataclass(frozen=True)
class ExperimentSpec:
    """单个正交层内的实验变体定义。"""

    experiment_id: str
    variant: str
    weight: float
    prerequisites: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExperimentSpec:
        return cls(
            experiment_id=str(data["experiment_id"]),
            variant=str(data["variant"]),
            weight=float(data["weight"]),
            prerequisites=tuple(str(p) for p in data.get("prerequisites", [])),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "variant": self.variant,
            "weight": self.weight,
            "prerequisites": list(self.prerequisites),
        }


@dataclass(frozen=True)
class LayerTopology:
    """单个正交实验层的拓扑与熔断状态快照。"""

    layer_id: str
    domain_id: str
    salt: str
    baseline_variant: str
    state: str
    version: int
    experiments: tuple[ExperimentSpec, ...]
    tripped_experiments: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LayerTopology:
        return cls(
            layer_id=str(data["layer_id"]),
            domain_id=str(data["domain_id"]),
            salt=str(data["salt"]),
            baseline_variant=str(data["baseline_variant"]),
            state=str(data.get("state", "ACTIVE")),
            version=int(data.get("version", 1)),
            experiments=tuple(
                ExperimentSpec.from_dict(exp) for exp in data.get("experiments", [])
            ),
            tripped_experiments=tuple(str(e) for e in data.get("tripped_experiments", [])),
        )


@dataclass(frozen=True)
class RouteRequest:
    """干线整车找货报价推荐分流请求。"""

    request_id: str
    driver_id: str
    lane_id: str
    quote_amount: float
    layer_ids: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not self.request_id or not self.request_id.strip():
            raise FreightABError("request_id must be non-empty")
        if not self.driver_id or not self.driver_id.strip():
            raise FreightABError("driver_id must be non-empty")
        if not self.lane_id or not self.lane_id.strip():
            raise FreightABError("lane_id must be non-empty")
        if self.quote_amount <= 0.0:
            raise FreightABError("quote_amount must be > 0")


@dataclass(frozen=True)
class LayerAssignment:
    """单个正交层的最终命中与回切结果。"""

    layer_id: str
    domain_id: str
    layer_version: int
    layer_state: str
    bucket_id: int
    matched_experiment_id: str
    assigned_experiment_id: str
    assigned_variant: str
    fallback_applied: bool
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "domain_id": self.domain_id,
            "layer_version": self.layer_version,
            "layer_state": self.layer_state,
            "bucket_id": self.bucket_id,
            "matched_experiment_id": self.matched_experiment_id,
            "assigned_experiment_id": self.assigned_experiment_id,
            "assigned_variant": self.assigned_variant,
            "fallback_applied": self.fallback_applied,
            "fallback_reason": self.fallback_reason,
        }


@dataclass(frozen=True)
class RoutingDecisionTicket:
    """完整多层正交分流裁决单。"""

    ticket_id: str
    request_id: str
    driver_id: str
    lane_id: str
    quote_amount: float
    routing_digest: str
    assignments: tuple[LayerAssignment, ...]
    fallback_layers: tuple[str, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "request_id": self.request_id,
            "driver_id": self.driver_id,
            "lane_id": self.lane_id,
            "quote_amount": self.quote_amount,
            "routing_digest": self.routing_digest,
            "assignments": [item.to_dict() for item in self.assignments],
            "fallback_layers": list(self.fallback_layers),
            "created_at": self.created_at,
        }
