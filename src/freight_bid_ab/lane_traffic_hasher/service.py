"""干线流量哈希分桶公开服务门面。"""

from __future__ import annotations

from typing import Sequence

from .bucket_hasher import (
    compute_salted_bucket,
    compute_uniformity_profile,
    evaluate_layer_orthogonality,
)
from .contracts import (
    BUCKET_SPACE,
    BucketAssignment,
    HashUnit,
    LayerHashSpec,
    OrthogonalityReport,
)


class LaneTrafficHasherService:
    """对外提供确定性多正交层分桶与独立性检验能力。"""

    def __init__(self, default_bucket_space: int = BUCKET_SPACE) -> None:
        if default_bucket_space <= 0:
            raise ValueError("default_bucket_space must be positive")
        self.default_bucket_space = default_bucket_space

    def hash_for_layer(
        self,
        unit: HashUnit,
        spec: LayerHashSpec,
    ) -> BucketAssignment:
        return compute_salted_bucket(unit, spec)

    def hash_across_layers(
        self,
        unit: HashUnit,
        specs: Sequence[LayerHashSpec],
    ) -> dict[str, BucketAssignment]:
        assignments: dict[str, BucketAssignment] = {}
        seen_salts: dict[str, str] = {}
        for spec in specs:
            if spec.layer_id in assignments:
                raise ValueError(f"Duplicate layer_id in hash request: {spec.layer_id}")
            if spec.salt in seen_salts:
                raise ValueError(
                    f"Salt collision detected between layers '{seen_salts[spec.salt]}' and '{spec.layer_id}'"
                )
            seen_salts[spec.salt] = spec.layer_id
            assignments[spec.layer_id] = compute_salted_bucket(unit, spec)
        return assignments

    def verify_orthogonality(
        self,
        units: list[HashUnit],
        layer_a: LayerHashSpec,
        layer_b: LayerHashSpec,
        num_bins: int = 10,
        max_cramers_v: float = 0.05,
        min_samples: int = 100,
    ) -> OrthogonalityReport:
        return evaluate_layer_orthogonality(
            units=units,
            layer_a=layer_a,
            layer_b=layer_b,
            num_bins=num_bins,
            max_cramers_v=max_cramers_v,
            min_samples=min_samples,
        )

    def audit_layer_uniformity(
        self,
        units: list[HashUnit],
        spec: LayerHashSpec,
        num_bins: int = 10,
    ) -> dict[str, float | int | list[int] | str]:
        buckets = [compute_salted_bucket(u, spec).bucket_id for u in units]
        profile = compute_uniformity_profile(
            buckets=buckets,
            num_bins=num_bins,
            bucket_space=spec.bucket_space,
        )
        return {
            "layer_id": spec.layer_id,
            **profile,
        }
