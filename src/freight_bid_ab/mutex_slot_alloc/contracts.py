"""互斥域流量槽位分配公开数据契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..core.ab_wal_store import FreightABError

TOTAL_BUCKETS: int = 10_000


class SlotConservationError(FreightABError):
    """互斥域桶位守恒或权重合法性异常。"""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message=message,
            error_code="ERR_BUCKET_CONSERVATION",
            status_code=422,
            details=details,
        )


@dataclass(frozen=True)
class ExperimentWeight:
    """单个实验在互斥域中的期望流量权重。"""

    experiment_id: str
    variant: str
    weight: float

    def __post_init__(self) -> None:
        if not self.experiment_id or not self.experiment_id.strip():
            raise SlotConservationError("experiment_id must be non-empty")
        if not self.variant or not self.variant.strip():
            raise SlotConservationError(f"variant must be non-empty for {self.experiment_id}")
        if self.weight < 0.0:
            raise SlotConservationError(
                f"Negative traffic weight {self.weight} for experiment '{self.experiment_id}'",
                details={"experiment_id": self.experiment_id, "weight": self.weight},
            )


@dataclass(frozen=True)
class BucketSlot:
    """互斥域内分配给单个实验的半开连续桶区间 [start_bucket, end_bucket)。"""

    experiment_id: str
    variant: str
    weight: float
    normalized_share: float
    bucket_count: int
    start_bucket: int
    end_bucket: int

    def contains(self, bucket_id: int) -> bool:
        return self.start_bucket <= bucket_id < self.end_bucket

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "variant": self.variant,
            "weight": self.weight,
            "normalized_share": round(self.normalized_share, 8),
            "bucket_count": self.bucket_count,
            "start_bucket": self.start_bucket,
            "end_bucket": self.end_bucket,
        }


@dataclass(frozen=True)
class DomainSlotPlan:
    """某个实验层对应的完整互斥域 10,000 桶分配方案。"""

    domain_id: str
    layer_id: str
    routing_digest: str
    total_buckets: int
    slots: tuple[BucketSlot, ...]

    @property
    def allocated_total(self) -> int:
        return sum(slot.bucket_count for slot in self.slots)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "layer_id": self.layer_id,
            "routing_digest": self.routing_digest,
            "total_buckets": self.total_buckets,
            "allocated_total": self.allocated_total,
            "slots": [slot.to_dict() for slot in self.slots],
        }
