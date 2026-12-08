"""单元测试：ortho_layer_router 正交实验路由、依赖环检测与熔断基线回切。"""

from __future__ import annotations

import unittest

from freight_bid_ab.ortho_layer_router.contracts import (
    CyclicDependencyError,
    RouteRequest,
)
from freight_bid_ab.ortho_layer_router.service import OrthoLayerRouterService


class TestOrthoLayerRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = OrthoLayerRouterService()
        self.base_layers = [
            {
                "layer_id": "layer_pricing",
                "domain_id": "dom_pricing",
                "salt": "salt_pricing_1",
                "baseline_variant": "price_base_v0",
                "state": "ACTIVE",
                "version": 1,
                "tripped_experiments": [],
                "experiments": [
                    {"experiment_id": "exp_p_base", "variant": "price_base_v0", "weight": 0.5, "prerequisites": []},
                    {"experiment_id": "exp_p_surge", "variant": "surge_v2", "weight": 0.5, "prerequisites": []},
                ],
            },
            {
                "layer_id": "layer_rank",
                "domain_id": "dom_rank",
                "salt": "salt_rank_2",
                "baseline_variant": "rank_base_v0",
                "state": "ACTIVE",
                "version": 1,
                "tripped_experiments": [],
                "experiments": [
                    {"experiment_id": "exp_r_base", "variant": "rank_base_v0", "weight": 0.4, "prerequisites": []},
                    {
                        "experiment_id": "exp_r_deadhead",
                        "variant": "deadhead_v3",
                        "weight": 0.6,
                        "prerequisites": ["exp_p_surge"],
                    },
                ],
            },
        ]

    def test_cycle_detection_returns_explicit_three_node_cycle_path(self) -> None:
        cyclic_layers = [
            {
                "layer_id": "layer_c",
                "domain_id": "dom_c",
                "salt": "salt_c",
                "baseline_variant": "base",
                "state": "ACTIVE",
                "version": 1,
                "experiments": [
                    {"experiment_id": "exp_alpha", "variant": "va", "weight": 1.0, "prerequisites": ["exp_beta"]},
                    {"experiment_id": "exp_beta", "variant": "vb", "weight": 1.0, "prerequisites": ["exp_gamma"]},
                    {"experiment_id": "exp_gamma", "variant": "vc", "weight": 1.0, "prerequisites": ["exp_alpha"]},
                ],
            }
        ]
        with self.assertRaises(CyclicDependencyError) as ctx:
            self.router.compile_topology(cyclic_layers, routing_digest="dig_cyc")
        cycle = ctx.exception.cycle_path
        self.assertEqual(cycle[0], cycle[-1])
        self.assertEqual(set(cycle), {"exp_alpha", "exp_beta", "exp_gamma"})
        self.assertEqual(ctx.exception.error_code, "ERR_CYCLIC_DEPENDENCY")

    def test_self_loop_prerequisite_cycle_rejected_with_path(self) -> None:
        self_loop = [
            {
                "layer_id": "layer_self",
                "domain_id": "dom_self",
                "salt": "salt_self",
                "baseline_variant": "base",
                "state": "ACTIVE",
                "version": 1,
                "experiments": [
                    {"experiment_id": "exp_loop", "variant": "vl", "weight": 1.0, "prerequisites": ["exp_loop"]},
                ],
            }
        ]
        with self.assertRaises(CyclicDependencyError) as ctx:
            self.router.compile_topology(self_loop, routing_digest="dig_self")
        self.assertEqual(ctx.exception.cycle_path, ["exp_loop", "exp_loop"])

    def test_acyclic_cross_layer_prerequisite_orders_parent_layer_first(self) -> None:
        reversed_layers = list(reversed(self.base_layers))
        ordered = self.router.compile_topology(reversed_layers, routing_digest="dig_dag")
        ids = [layer.layer_id for layer in ordered]
        self.assertLess(ids.index("layer_pricing"), ids.index("layer_rank"))

    def test_tripped_layer_forces_baseline_fallback_variant(self) -> None:
        layers = [dict(layer) for layer in self.base_layers]
        layers[0] = {**layers[0], "state": "TRIPPED", "version": 2}
        req = RouteRequest("REQ-T1", "DRV-1002", "SH-CD", 5800.0)
        ticket = self.router.route(req, layers, routing_digest="dig_tripped")
        pricing_assign = next(a for a in ticket.assignments if a.layer_id == "layer_pricing")
        self.assertTrue(pricing_assign.fallback_applied)
        self.assertEqual(pricing_assign.fallback_reason, "layer_tripped")
        self.assertEqual(pricing_assign.assigned_variant, "price_base_v0")
        self.assertIn("layer_pricing", ticket.fallback_layers)

    def test_tripped_experiment_subset_falls_back_only_when_matched(self) -> None:
        layers = [
            {
                "layer_id": "layer_sub",
                "domain_id": "dom_sub",
                "salt": "salt_sub",
                "baseline_variant": "base_v0",
                "state": "ACTIVE",
                "version": 2,
                "tripped_experiments": ["exp_only"],
                "experiments": [
                    {"experiment_id": "exp_only", "variant": "risky_v9", "weight": 1.0, "prerequisites": []},
                ],
            }
        ]
        req = RouteRequest("REQ-S1", "DRV-4001", "GZ-WH", 4200.0)
        ticket = self.router.route(req, layers, routing_digest="dig_sub")
        assign = ticket.assignments[0]
        self.assertTrue(assign.fallback_applied)
        self.assertEqual(assign.fallback_reason, "experiment_tripped")
        self.assertEqual(assign.assigned_variant, "base_v0")

    def test_unmet_prerequisite_falls_back_to_baseline(self) -> None:
        layers = [
            {
                "layer_id": "layer_pricing",
                "domain_id": "dom_pricing",
                "salt": "salt_pricing_1",
                "baseline_variant": "price_base_v0",
                "state": "ACTIVE",
                "version": 1,
                "tripped_experiments": [],
                "experiments": [
                    {"experiment_id": "exp_p_base", "variant": "price_base_v0", "weight": 1.0, "prerequisites": []},
                ],
            },
            {
                "layer_id": "layer_rank",
                "domain_id": "dom_rank",
                "salt": "salt_rank_2",
                "baseline_variant": "rank_base_v0",
                "state": "ACTIVE",
                "version": 1,
                "tripped_experiments": [],
                "experiments": [
                    {
                        "experiment_id": "exp_r_deadhead",
                        "variant": "deadhead_v3",
                        "weight": 1.0,
                        "prerequisites": ["exp_p_surge"],
                    },
                ],
            },
        ]
        req = RouteRequest("REQ-PRE", "DRV-5001", "BJ-XA", 6100.0)
        ticket = self.router.route(req, layers, routing_digest="dig_pre")
        rank_assign = next(a for a in ticket.assignments if a.layer_id == "layer_rank")
        self.assertTrue(rank_assign.fallback_applied)
        self.assertIn("prerequisite_unmet", rank_assign.fallback_reason or "")
        self.assertEqual(rank_assign.assigned_variant, "rank_base_v0")

    def test_router_topology_cache_invalidates_on_digest_change(self) -> None:
        self.router.compile_topology(self.base_layers, routing_digest="dig_1")
        self.assertTrue(self.router.has_cached_topology)
        invalidated = self.router.invalidate_on_digest_change("dig_2")
        self.assertTrue(invalidated)
        self.assertFalse(self.router.has_cached_topology)
        self.assertEqual(self.router.cached_digest, "dig_2")


if __name__ == "__main__":
    unittest.main()
