"""最大余额法 10,000 桶严格守恒切分与无重叠区间定位实现。"""

from __future__ import annotations

import bisect
import math
from typing import Sequence

from .contracts import (
    TOTAL_BUCKETS,
    BucketSlot,
    DomainSlotPlan,
    ExperimentWeight,
    SlotConservationError,
)


def allocate_mutex_slots(
    domain_id: str,
    layer_id: str,
    weights: Sequence[ExperimentWeight],
    routing_digest: str = "",
    total_buckets: int = TOTAL_BUCKETS,
) -> DomainSlotPlan:
    """使用最大余额法（Hamilton 方法）将互斥域实验权重精确切分为守恒的整数桶区间。"""
    if total_buckets <= 0:
        raise SlotConservationError(f"total_buckets must be positive, got {total_buckets}")
    if not weights:
        raise SlotConservationError(
            f"Layer '{layer_id}' has no experiments to allocate",
            details={"layer_id": layer_id, "domain_id": domain_id},
        )

    seen_ids: set[str] = set()
    total_weight = 0.0
    for item in weights:
        if item.experiment_id in seen_ids:
            raise SlotConservationError(
                f"Duplicate experiment_id '{item.experiment_id}' in mutex domain '{domain_id}'",
                details={"experiment_id": item.experiment_id, "domain_id": domain_id},
            )
        seen_ids.add(item.experiment_id)
        if not math.isfinite(item.weight) or item.weight < 0.0:
            raise SlotConservationError(
                f"Invalid weight {item.weight} for experiment '{item.experiment_id}'",
                details={"experiment_id": item.experiment_id},
            )
        total_weight += item.weight

    if total_weight <= 0.0:
        raise SlotConservationError(
            f"Sum of experiment weights must be > 0 for layer '{layer_id}'",
            details={"layer_id": layer_id, "total_weight": total_weight},
        )

    exact_quotas: list[tuple[int, ExperimentWeight, float, int, float]] = []
    floor_sum = 0
    for idx, item in enumerate(weights):
        share = item.weight / total_weight
        exact = share * total_buckets
        base_buckets = math.floor(exact)
        remainder = exact - base_buckets
        floor_sum += base_buckets
        exact_quotas.append((idx, item, share, base_buckets, remainder))

    remaining = total_buckets - floor_sum
    ranked_for_bonus = sorted(
        exact_quotas,
        key=lambda row: (-row[4], row[1].experiment_id),
    )
    bonus_by_idx: dict[int, int] = {row[0]: 0 for row in exact_quotas}
    for pos in range(remaining):
        target_idx = ranked_for_bonus[pos][0]
        bonus_by_idx[target_idx] += 1

    slots: list[BucketSlot] = []
    cursor = 0
    for idx, item, share, base_buckets, _ in exact_quotas:
        count = base_buckets + bonus_by_idx[idx]
        start_bucket = cursor
        end_bucket = cursor + count
        cursor = end_bucket
        slots.append(
            BucketSlot(
                experiment_id=item.experiment_id,
                variant=item.variant,
                weight=item.weight,
                normalized_share=share,
                bucket_count=count,
                start_bucket=start_bucket,
                end_bucket=end_bucket,
            )
        )

    plan = DomainSlotPlan(
        domain_id=domain_id,
        layer_id=layer_id,
        routing_digest=routing_digest,
        total_buckets=total_buckets,
        slots=tuple(slots),
    )
    verify_plan_invariants(plan)
    return plan


def verify_plan_invariants(plan: DomainSlotPlan) -> dict[str, bool | int]:
    """验证互斥域槽位分配满足总量守恒、区间连续、零空洞与零重叠。"""
    expected_cursor = 0
    total_allocated = 0
    for slot in plan.slots:
        if slot.bucket_count < 0:
            raise SlotConservationError(
                f"Negative bucket_count in slot '{slot.experiment_id}'",
                details={"slot": slot.to_dict()},
            )
        if slot.start_bucket != expected_cursor:
            raise SlotConservationError(
                f"Gap or overlap detected at slot '{slot.experiment_id}': "
                f"expected start {expected_cursor}, got {slot.start_bucket}",
                details={"slot": slot.to_dict(), "expected_start": expected_cursor},
            )
        if slot.end_bucket != slot.start_bucket + slot.bucket_count:
            raise SlotConservationError(
                f"Inconsistent slot width for '{slot.experiment_id}'",
                details={"slot": slot.to_dict()},
            )
        expected_cursor = slot.end_bucket
        total_allocated += slot.bucket_count

    if total_allocated != plan.total_buckets or expected_cursor != plan.total_buckets:
        raise SlotConservationError(
            f"Bucket conservation violated: allocated {total_allocated} != {plan.total_buckets}",
            details={"allocated": total_allocated, "expected": plan.total_buckets},
        )
    return {
        "conserved": True,
        "contiguous": True,
        "non_overlapping": True,
        "allocated_total": total_allocated,
    }


def locate_slot_for_bucket(plan: DomainSlotPlan, bucket_id: int) -> BucketSlot:
    """在已验证的互斥域槽位计划中通过二分查找定位目标桶所属实验。"""
    if bucket_id < 0 or bucket_id >= plan.total_buckets:
        raise SlotConservationError(
            f"Bucket {bucket_id} out of range [0, {plan.total_buckets})",
            details={"bucket_id": bucket_id, "total_buckets": plan.total_buckets},
        )
    active_slots = [slot for slot in plan.slots if slot.bucket_count > 0]
    if not active_slots:
        raise SlotConservationError(f"No non-empty slot available in layer '{plan.layer_id}'")
    upper_bounds = [slot.end_bucket for slot in active_slots]
    pos = bisect.bisect_right(upper_bounds, bucket_id)
    if pos >= len(active_slots):
        raise SlotConservationError(f"Bucket {bucket_id} not covered by layer '{plan.layer_id}'")
    matched = active_slots[pos]
    if not matched.contains(bucket_id):
        raise SlotConservationError(f"Bucket {bucket_id} failed containment check in '{plan.layer_id}'")
    return matched
