"""多层正交实验路由、三色 DFS 依赖环检测与熔断基线回切核心逻辑。"""

from __future__ import annotations

import uuid
from typing import Sequence

from ..core.ab_wal_store import utc_now_iso
from ..lane_traffic_hasher.contracts import HashUnit, LayerHashSpec
from ..lane_traffic_hasher.service import LaneTrafficHasherService
from ..mutex_slot_alloc.contracts import ExperimentWeight
from ..mutex_slot_alloc.service import MutexSlotAllocatorService
from .contracts import (
    CyclicDependencyError,
    LayerAssignment,
    LayerTopology,
    RouteRequest,
    RoutingDecisionTicket,
)


def build_prerequisite_graph(layers: Sequence[LayerTopology]) -> dict[str, list[str]]:
    """提取全部实验节点及其前置依赖边。"""
    graph: dict[str, list[str]] = {}
    for layer in layers:
        for exp in layer.experiments:
            graph.setdefault(exp.experiment_id, [])
            for prereq in exp.prerequisites:
                graph[exp.experiment_id].append(prereq)
                graph.setdefault(prereq, [])
    return graph


def detect_experiment_cycles(layers: Sequence[LayerTopology]) -> list[str] | None:
    """使用三色 DFS 检测实验前置依赖环路；若存在则返回显式环路路径。"""
    graph = build_prerequisite_graph(layers)
    color: dict[str, int] = {node: 0 for node in graph}
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        color[node] = 1
        stack.append(node)
        for dep in graph.get(node, ()):
            dep_state = color.get(dep, 0)
            if dep_state == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if dep_state == 0:
                found = dfs(dep)
                if found is not None:
                    return found
        stack.pop()
        color[node] = 2
        return None

    for exp_id in sorted(graph.keys()):
        if color[exp_id] == 0:
            cycle = dfs(exp_id)
            if cycle is not None:
                return cycle
    return None


def validate_and_order_layers(layers: Sequence[LayerTopology]) -> list[LayerTopology]:
    """校验实验依赖无环，并按层间前置依赖做稳定拓扑排序。"""
    cycle = detect_experiment_cycles(layers)
    if cycle is not None:
        raise CyclicDependencyError(cycle)

    exp_to_layer: dict[str, str] = {}
    for layer in layers:
        for exp in layer.experiments:
            exp_to_layer[exp.experiment_id] = layer.layer_id

    layer_deps: dict[str, set[str]] = {layer.layer_id: set() for layer in layers}
    for layer in layers:
        for exp in layer.experiments:
            for prereq in exp.prerequisites:
                parent_layer = exp_to_layer.get(prereq)
                if parent_layer and parent_layer != layer.layer_id:
                    layer_deps[layer.layer_id].add(parent_layer)

    by_id = {layer.layer_id: layer for layer in layers}
    visited: dict[str, int] = {}
    ordered: list[LayerTopology] = []
    layer_stack: list[str] = []

    def visit_layer(lid: str) -> None:
        state = visited.get(lid, 0)
        if state == 2:
            return
        if state == 1:
            idx = layer_stack.index(lid)
            raise CyclicDependencyError(layer_stack[idx:] + [lid])
        visited[lid] = 1
        layer_stack.append(lid)
        for dep_lid in sorted(layer_deps[lid]):
            visit_layer(dep_lid)
        layer_stack.pop()
        visited[lid] = 2
        ordered.append(by_id[lid])

    for lid in sorted(by_id.keys()):
        visit_layer(lid)
    return ordered


def route_request_through_layers(
    request: RouteRequest,
    ordered_layers: Sequence[LayerTopology],
    routing_digest: str,
    hasher: LaneTrafficHasherService,
    allocator: MutexSlotAllocatorService,
) -> RoutingDecisionTicket:
    """按正交层拓扑对单条找货请求执行确定性分流，已熔断或前置未满足时强制回切基线。"""
    selected_filter = set(request.layer_ids)
    active_layers = [
        layer
        for layer in ordered_layers
        if not selected_filter or layer.layer_id in selected_filter
    ]

    unit = HashUnit(
        driver_id=request.driver_id,
        lane_id=request.lane_id,
        request_id=request.request_id,
    )

    assignments: list[LayerAssignment] = []
    fallback_layers: list[str] = []
    granted_experiments: set[str] = set()

    for layer in active_layers:
        hash_spec = LayerHashSpec(layer_id=layer.layer_id, salt=layer.salt)
        bucket_res = hasher.hash_for_layer(unit, hash_spec)

        weights = [
            ExperimentWeight(
                experiment_id=exp.experiment_id,
                variant=exp.variant,
                weight=exp.weight,
            )
            for exp in layer.experiments
        ]
        slot_plan = allocator.get_or_build_plan(
            domain_id=layer.domain_id,
            layer_id=layer.layer_id,
            weights=weights,
            routing_digest=routing_digest,
        )
        matched_slot = allocator.resolve_bucket(slot_plan, bucket_res.bucket_id)
        exp_spec = next(
            exp for exp in layer.experiments if exp.experiment_id == matched_slot.experiment_id
        )

        fallback_applied = False
        fallback_reason: str | None = None
        assigned_exp = exp_spec.experiment_id
        assigned_variant = exp_spec.variant

        if layer.state == "TRIPPED":
            fallback_applied = True
            fallback_reason = "layer_tripped"
            assigned_exp = f"{layer.layer_id}::baseline"
            assigned_variant = layer.baseline_variant
        elif exp_spec.experiment_id in layer.tripped_experiments:
            fallback_applied = True
            fallback_reason = "experiment_tripped"
            assigned_exp = f"{layer.layer_id}::baseline"
            assigned_variant = layer.baseline_variant
        elif exp_spec.prerequisites:
            missing_prereqs = [
                prereq for prereq in exp_spec.prerequisites if prereq not in granted_experiments
            ]
            if missing_prereqs:
                fallback_applied = True
                fallback_reason = f"prerequisite_unmet:{','.join(missing_prereqs)}"
                assigned_exp = f"{layer.layer_id}::baseline"
                assigned_variant = layer.baseline_variant

        if fallback_applied:
            fallback_layers.append(layer.layer_id)
        else:
            granted_experiments.add(assigned_exp)

        assignments.append(
            LayerAssignment(
                layer_id=layer.layer_id,
                domain_id=layer.domain_id,
                layer_version=layer.version,
                layer_state=layer.state,
                bucket_id=bucket_res.bucket_id,
                matched_experiment_id=exp_spec.experiment_id,
                assigned_experiment_id=assigned_exp,
                assigned_variant=assigned_variant,
                fallback_applied=fallback_applied,
                fallback_reason=fallback_reason,
            )
        )

    ticket_id = f"TKT-{uuid.uuid4().hex[:12].upper()}"
    return RoutingDecisionTicket(
        ticket_id=ticket_id,
        request_id=request.request_id,
        driver_id=request.driver_id,
        lane_id=request.lane_id,
        quote_amount=request.quote_amount,
        routing_digest=routing_digest,
        assignments=tuple(assignments),
        fallback_layers=tuple(fallback_layers),
        created_at=utc_now_iso(),
    )
