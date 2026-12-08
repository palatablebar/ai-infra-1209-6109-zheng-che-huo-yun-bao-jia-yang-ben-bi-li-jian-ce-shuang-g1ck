"""干线流量哈希分桶模块公开数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BUCKET_SPACE: int = 10_000
VALID_UNIT_SCOPES: tuple[str, ...] = ("driver", "driver_lane", "lane")


@dataclass(frozen=True)
class HashUnit:
    """参与正交分流的干线请求实体。"""

    driver_id: str
    lane_id: str = ""
    request_id: str = ""

    def __post_init__(self) -> None:
        if not self.driver_id or not self.driver_id.strip():
            raise ValueError("driver_id must be a non-empty string")
        if self.lane_id is None:
            raise ValueError("lane_id cannot be None")

    def canonical_key(self, scope: str = "driver_lane") -> str:
        if scope not in VALID_UNIT_SCOPES:
            raise ValueError(f"Unsupported unit scope '{scope}', expected one of {VALID_UNIT_SCOPES}")
        driver = self.driver_id.strip()
        lane = self.lane_id.strip()
        if scope == "driver":
            return f"drv:{driver}"
        if scope == "lane":
            return f"lane:{lane or driver}"
        return f"drv:{driver}|lane:{lane}"

    def to_dict(self) -> dict[str, str]:
        return {
            "driver_id": self.driver_id,
            "lane_id": self.lane_id,
            "request_id": self.request_id,
        }


@dataclass(frozen=True)
class LayerHashSpec:
    """单个正交实验层的盐值哈希配置。"""

    layer_id: str
    salt: str
    unit_scope: str = "driver_lane"
    bucket_space: int = BUCKET_SPACE

    def __post_init__(self) -> None:
        if not self.layer_id or not self.layer_id.strip():
            raise ValueError("layer_id must be non-empty")
        if not self.salt or not self.salt.strip():
            raise ValueError("salt must be non-empty")
        if self.unit_scope not in VALID_UNIT_SCOPES:
            raise ValueError(f"Unsupported unit_scope: {self.unit_scope}")
        if self.bucket_space <= 0:
            raise ValueError("bucket_space must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "salt": self.salt,
            "unit_scope": self.unit_scope,
            "bucket_space": self.bucket_space,
        }


@dataclass(frozen=True)
class BucketAssignment:
    """单次哈希分桶输出。"""

    layer_id: str
    unit_key: str
    bucket_id: int
    hash_prefix: str
    bucket_space: int = BUCKET_SPACE

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "unit_key": self.unit_key,
            "bucket_id": self.bucket_id,
            "hash_prefix": self.hash_prefix,
            "bucket_space": self.bucket_space,
        }


@dataclass(frozen=True)
class OrthogonalityReport:
    """两层正交独立性检验报告。"""

    layer_a: str
    layer_b: str
    sample_size: int
    num_bins: int
    chi_square: float
    degrees_of_freedom: int
    cramers_v: float
    max_cramers_v: float
    orthogonal: bool
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_a": self.layer_a,
            "layer_b": self.layer_b,
            "sample_size": self.sample_size,
            "num_bins": self.num_bins,
            "chi_square": round(self.chi_square, 6),
            "degrees_of_freedom": self.degrees_of_freedom,
            "cramers_v": round(self.cramers_v, 6),
            "max_cramers_v": self.max_cramers_v,
            "orthogonal": self.orthogonal,
            "warnings": list(self.warnings),
        }
