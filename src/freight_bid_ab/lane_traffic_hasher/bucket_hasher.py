"""SHA-256 确定性盐值分桶与列联表正交性统计实现。"""

from __future__ import annotations

import hashlib
import math
from typing import Iterable

from .contracts import (
    BUCKET_SPACE,
    BucketAssignment,
    HashUnit,
    LayerHashSpec,
    OrthogonalityReport,
)


def compute_salted_bucket(
    unit: HashUnit,
    spec: LayerHashSpec,
) -> BucketAssignment:
    """基于层盐值与请求实体执行确定性 SHA-256 哈希并映射至 [0, bucket_space)。"""
    unit_key = unit.canonical_key(spec.unit_scope)
    material = f"{spec.salt}::{spec.layer_id}::{unit_key}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    numeric_hash = int.from_bytes(digest[:8], byteorder="big", signed=False)
    bucket_id = numeric_hash % spec.bucket_space
    return BucketAssignment(
        layer_id=spec.layer_id,
        unit_key=unit_key,
        bucket_id=bucket_id,
        hash_prefix=digest[:8].hex(),
        bucket_space=spec.bucket_space,
    )


def compute_uniformity_profile(
    buckets: Iterable[int],
    num_bins: int = 10,
    bucket_space: int = BUCKET_SPACE,
) -> dict[str, float | int | list[int]]:
    """检查单层哈希桶分布均匀性，返回各箱频数、卡方值与最大相对偏差。"""
    if num_bins < 2:
        raise ValueError("num_bins must be >= 2")
    if bucket_space < num_bins:
        raise ValueError("bucket_space must be >= num_bins")

    counts = [0] * num_bins
    total = 0
    for bucket in buckets:
        if bucket < 0 or bucket >= bucket_space:
            raise ValueError(f"Bucket {bucket} out of range [0, {bucket_space})")
        bin_idx = min(num_bins - 1, (bucket * num_bins) // bucket_space)
        counts[bin_idx] += 1
        total += 1

    if total == 0:
        return {
            "sample_size": 0,
            "num_bins": num_bins,
            "bin_counts": counts,
            "chi_square": 0.0,
            "max_relative_deviation": 0.0,
        }

    expected = total / num_bins
    chi_sq = sum(((obs - expected) ** 2) / expected for obs in counts)
    max_rel_dev = max(abs(obs - expected) / expected for obs in counts)
    return {
        "sample_size": total,
        "num_bins": num_bins,
        "bin_counts": counts,
        "chi_square": round(chi_sq, 6),
        "max_relative_deviation": round(max_rel_dev, 6),
    }


def evaluate_layer_orthogonality(
    units: list[HashUnit],
    layer_a: LayerHashSpec,
    layer_b: LayerHashSpec,
    num_bins: int = 10,
    max_cramers_v: float = 0.05,
    min_samples: int = 100,
) -> OrthogonalityReport:
    """使用列联表皮尔逊卡方与 Cramér's V 校验两个正交层的分桶统计独立性。"""
    if num_bins < 2:
        raise ValueError("num_bins must be >= 2")

    warnings: list[str] = []
    if layer_a.salt == layer_b.salt and layer_a.layer_id == layer_b.layer_id:
        warnings.append("identical_layer_and_salt")
    elif layer_a.salt == layer_b.salt:
        warnings.append("shared_layer_salt")

    sample_size = len(units)
    if sample_size == 0:
        warnings.append("empty_unit_sample")
        return OrthogonalityReport(
            layer_a=layer_a.layer_id,
            layer_b=layer_b.layer_id,
            sample_size=0,
            num_bins=num_bins,
            chi_square=0.0,
            degrees_of_freedom=(num_bins - 1) ** 2,
            cramers_v=0.0,
            max_cramers_v=max_cramers_v,
            orthogonal=False,
            warnings=tuple(warnings),
        )

    if sample_size < min_samples:
        warnings.append(f"sample_below_recommended_min:{min_samples}")

    table = [[0] * num_bins for _ in range(num_bins)]
    row_totals = [0] * num_bins
    col_totals = [0] * num_bins

    for unit in units:
        assign_a = compute_salted_bucket(unit, layer_a)
        assign_b = compute_salted_bucket(unit, layer_b)
        row_idx = min(num_bins - 1, (assign_a.bucket_id * num_bins) // layer_a.bucket_space)
        col_idx = min(num_bins - 1, (assign_b.bucket_id * num_bins) // layer_b.bucket_space)
        table[row_idx][col_idx] += 1
        row_totals[row_idx] += 1
        col_totals[col_idx] += 1

    chi_square = 0.0
    for r in range(num_bins):
        if row_totals[r] == 0:
            continue
        for c in range(num_bins):
            if col_totals[c] == 0:
                continue
            expected = (row_totals[r] * col_totals[c]) / sample_size
            if expected > 0.0:
                diff = table[r][c] - expected
                chi_square += (diff * diff) / expected

    dof = (num_bins - 1) * (num_bins - 1)
    denom = sample_size * max(1, num_bins - 1)
    cramers_v = math.sqrt(chi_square / denom) if denom > 0 else 0.0
    is_orthogonal = (
        cramers_v <= max_cramers_v
        and "identical_layer_and_salt" not in warnings
        and sample_size > 0
    )

    return OrthogonalityReport(
        layer_a=layer_a.layer_id,
        layer_b=layer_b.layer_id,
        sample_size=sample_size,
        num_bins=num_bins,
        chi_square=chi_square,
        degrees_of_freedom=dof,
        cramers_v=cramers_v,
        max_cramers_v=max_cramers_v,
        orthogonal=is_orthogonal,
        warnings=tuple(warnings),
    )
