"""熔断状态机控制命令与失效广播公开数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.ab_wal_store import FreightABError


@dataclass(frozen=True)
class TripCommand:
    """触发实验层熔断命令，强制携带乐观锁期望版本号。"""

    layer_id: str
    expected_version: int
    reason: str
    actor: str = "guardrail_monitor"
    tripped_experiments: tuple[str, ...] = field(default_factory=tuple)
    trigger_metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.layer_id or not self.layer_id.strip():
            raise FreightABError("layer_id must be non-empty")
        if self.expected_version < 1:
            raise FreightABError("expected_version must be >= 1")
        if not self.reason or not self.reason.strip():
            raise FreightABError("reason must be non-empty")


@dataclass(frozen=True)
class RecoverCommand:
    """恢复已熔断实验层命令，强制携带乐观锁期望版本号。"""

    layer_id: str
    expected_version: int
    reason: str
    actor: str = "ops_oncall"

    def __post_init__(self) -> None:
        if not self.layer_id or not self.layer_id.strip():
            raise FreightABError("layer_id must be non-empty")
        if self.expected_version < 1:
            raise FreightABError("expected_version must be >= 1")
        if not self.reason or not self.reason.strip():
            raise FreightABError("reason must be non-empty")


@dataclass(frozen=True)
class InvalidationBroadcastResult:
    """routing_digest 变更向跨模块广播缓存失效的执行回执。"""

    routing_digest: str
    invalidated_modules: tuple[str, ...]
    unchanged_modules: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "routing_digest": self.routing_digest,
            "invalidated_modules": list(self.invalidated_modules),
            "unchanged_modules": list(self.unchanged_modules),
        }


@dataclass(frozen=True)
class BreakerStatus:
    """单个实验层当前熔断状态与版本摘要。"""

    layer_id: str
    domain_id: str
    state: str
    version: int
    tripped_experiments: tuple[str, ...]
    routing_digest: str
    updated_at: str
    updated_by: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "domain_id": self.domain_id,
            "state": self.state,
            "version": self.version,
            "tripped_experiments": list(self.tripped_experiments),
            "routing_digest": self.routing_digest,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AutoTripDecision:
    """综合爽约护栏与 SRM 检测给出的自动熔断裁决。"""

    should_trip: bool
    reasons: tuple[str, ...]
    tripped_experiments: tuple[str, ...]
    trigger_metrics: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "should_trip": self.should_trip,
            "reasons": list(self.reasons),
            "tripped_experiments": list(self.tripped_experiments),
            "trigger_metrics": dict(self.trigger_metrics),
        }
