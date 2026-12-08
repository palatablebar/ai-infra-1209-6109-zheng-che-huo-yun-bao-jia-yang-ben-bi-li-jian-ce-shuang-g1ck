"""freight_bid_ab 命令行工具：提供 demo、degraded、分流、护栏评估与熔断操作。"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from .breaker_state_ctl.contracts import RecoverCommand, TripCommand
from .core.ab_wal_store import FreightABError, load_json_file
from .noshow_guardrail.contracts import ExposureOutcome, PrePeriodRecord, TemporalLeakageError
from .ortho_layer_router.contracts import CyclicDependencyError, LayerTopology, RouteRequest
from .server import FreightBidABApp, create_app


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _synthesize_arm_samples(
    prefix: str,
    exposures: int,
    deals: int,
    noshows: int,
    base_price: float,
    experiment_start_ts: int,
) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = []
    for idx in range(exposures):
        accepted = 1 if idx < deals else 0
        noshow = 1 if idx < noshows else 0
        samples.append(
            {
                "driver_id": f"{prefix}-{idx:04d}",
                "exposed": 1,
                "accepted": accepted,
                "noshow": noshow,
                "quote_price": base_price + (idx % 7) * 0.001,
                "pre_covariate": 0.025 + (idx % 5) * 0.006,
                "recorded_ts": experiment_start_ts + 600 + idx * 15,
            }
        )
    return samples


def run_demo_scenario(db_path: str | Path | None = None) -> dict[str, Any]:
    """执行端到端正常业务流程演示：正交分流 -> 爽约飙升检测 -> 乐观锁熔断 -> 回切验证 -> 恢复。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="freight_bid_ab_demo_"))
    resolved_db = Path(db_path) if db_path else tmp_dir / "demo.sqlite3"
    app = create_app(db_path=resolved_db)

    sample_file = _repo_root() / "sample_data" / "freight_exposures.json"
    sample_data = load_json_file(sample_file)
    start_ts = int(sample_data["experiment_start_ts"])

    initial_digest = app.store.get_routing_digest()
    first_req = sample_data["sample_requests"][0]
    _, ticket_before = app.dispatch("POST", "/api/ab/route", first_req)

    ctrl_seed = sample_data["control_summary_seed"]
    trt_seed = sample_data["treatment_spike_seed"]
    ctrl_samples = _synthesize_arm_samples(
        "CTRL",
        ctrl_seed["exposures"],
        ctrl_seed["deals"],
        ctrl_seed["noshows"],
        ctrl_seed["base_quote_price"],
        start_ts,
    )
    trt_samples = _synthesize_arm_samples(
        "TRT",
        trt_seed["exposures"],
        trt_seed["deals"],
        trt_seed["noshows"],
        trt_seed["base_quote_price"],
        start_ts,
    )

    _, guardrail_resp = app.dispatch(
        "POST",
        "/api/ab/guardrail",
        {
            "layer_id": sample_data["layer_id"],
            "experiment_id": sample_data["experiment_id"],
            "experiment_start_ts": start_ts,
            "pre_history": sample_data["pre_history"],
            "control_samples": ctrl_samples,
            "treatment_samples": trt_samples,
            "expected_ratios": {
                "exp_baseline_pricing": 0.50,
                "exp_dynamic_surge_bid": 0.30,
                "exp_backhaul_discount": 0.20,
            },
            "observed_counts": {
                "exp_baseline_pricing": 502,
                "exp_dynamic_surge_bid": 298,
                "exp_backhaul_discount": 200,
            },
            "auto_trip": True,
            "actor": "cli_demo",
        },
    )

    tripped_digest = app.store.get_routing_digest()
    _, ticket_after_trip = app.dispatch(
        "POST",
        "/api/ab/route",
        {**first_req, "request_id": f"{first_req['request_id']}-AFTER-TRIP"},
    )

    layer_after_trip = app.store.get_layer(sample_data["layer_id"])
    _, recover_resp = app.dispatch(
        "POST",
        "/api/breaker/recover",
        {
            "layer_id": sample_data["layer_id"],
            "expected_version": layer_after_trip["version"],
            "reason": "pricing_model_patched_and_verified",
            "actor": "cli_demo",
        },
    )

    export_file = app.journal.export_snapshot(tmp_dir / "demo_journal_snapshot.json")
    return {
        "mode": "demo",
        "initial_digest": initial_digest,
        "tripped_digest": tripped_digest,
        "recovered_digest": app.store.get_routing_digest(),
        "ticket_before_trip": ticket_before,
        "guardrail_auto_trip": guardrail_resp,
        "ticket_after_trip": ticket_after_trip,
        "recover_result": recover_resp,
        "exported_journal_path": str(export_file),
    }


def run_degraded_scenario() -> dict[str, Any]:
    """演练只读阻塞回退、依赖环路拦截、极端 SRM 对数似然、空正样本护栏与时间泄露拦截。"""
    tmp_dir = Path(tempfile.mkdtemp(prefix="freight_bid_ab_degraded_"))
    blocker_file = tmp_dir / "readonly_blocker"
    blocker_file.write_text("occupied_by_regular_file", encoding="utf-8")
    blocked_db_path = blocker_file / "state.sqlite3"

    app = create_app(db_path=blocked_db_path)
    dirty = load_json_file(_repo_root() / "sample_data" / "dirty_srm_metrics.json")
    layers_doc = load_json_file(_repo_root() / "sample_data" / "experiment_layers.json")

    cycle_error: dict[str, Any] = {}
    cyclic_layer = LayerTopology.from_dict(
        {
            "layer_id": "layer_cyclic_test",
            "domain_id": "dom_cyclic",
            "salt": "salt_cyclic",
            "baseline_variant": "base",
            "state": "ACTIVE",
            "version": 1,
            "experiments": [
                {
                    "experiment_id": item["experiment_id"],
                    "variant": f"var_{idx}",
                    "weight": 1.0,
                    "prerequisites": item["prerequisites"],
                }
                for idx, item in enumerate(layers_doc["cyclic_invalid_example"])
            ],
        }
    )
    try:
        app.router.compile_topology([cyclic_layer], routing_digest="cyclic_check")
    except CyclicDependencyError as exc:
        cycle_error = exc.to_payload()

    srm_extreme = app.srm.detect(
        layer_id="layer_quote_pricing",
        expected_ratios=dirty["expected_ratios"],
        observed_counts=dirty["observed_counts_severe_srm"],
        override_log_likelihoods=dirty["extreme_log_likelihoods"],
    )

    exposures_doc = load_json_file(_repo_root() / "sample_data" / "freight_exposures.json")
    start_ts = int(exposures_doc["experiment_start_ts"])
    empty_arm_eval = app.guardrail.evaluate(
        layer_id="layer_quote_pricing",
        experiment_id="exp_dynamic_surge_bid",
        experiment_start_ts=start_ts,
        pre_history=exposures_doc["pre_history"],
        control_samples=[],
        treatment_samples=dirty["zero_positive_treatment_arm"],
    )

    leakage_error: dict[str, Any] = {}
    try:
        app.guardrail.fit_cuped(
            pre_history=exposures_doc["pre_history"] + [dirty["leaked_post_covariate_record"]],
            experiment_start_ts=start_ts,
            strict_temporal_guard=True,
        )
    except TemporalLeakageError as exc:
        leakage_error = exc.to_payload()

    return {
        "mode": "degraded",
        "degraded_storage": app.store.degraded_storage,
        "fallback_reason": app.store.fallback_reason,
        "active_storage_path": str(app.store.active_path),
        "cycle_detection": cycle_error,
        "extreme_srm": srm_extreme.to_dict(),
        "empty_positive_guardrail": empty_arm_eval.to_dict(),
        "temporal_leakage_guard": leakage_error,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freight-bid-ab",
        description="整车货运报价推荐正交实验分流与爽约飙升熔断 CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="运行完整端到端演示（分流、护栏熔断、恢复）")
    p_demo.add_argument("--db", default=None, help="可选 SQLite 状态库路径")

    sub.add_parser("degraded", help="运行只读降级、依赖环检测、极端 SRM 与空样本演练")

    p_route = sub.add_parser("route-request", help="执行单条干线货运报价推荐请求正交分流")
    p_route.add_argument("--request-id", default="REQ-CLI-001")
    p_route.add_argument("--driver", required=True, help="司机 ID")
    p_route.add_argument("--lane", required=True, help="干线 OD（如 SH-CD）")
    p_route.add_argument("--quote", type=float, required=True, help="基准报价（元）")
    p_route.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_guard = sub.add_parser("evaluate-guardrail", help="读取 JSON 输入文件评估爽约率护栏与 SRM")
    p_guard.add_argument("--input", required=True, help="包含评估参数的 JSON 文件路径")
    p_guard.add_argument("--auto-trip", action="store_true", help="命中条件时自动执行熔断")
    p_guard.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_trip = sub.add_parser("trip-breaker", help="手动按乐观锁版本号触发实验层熔断")
    p_trip.add_argument("--layer", required=True)
    p_trip.add_argument("--expected-version", type=int, required=True)
    p_trip.add_argument("--reason", required=True)
    p_trip.add_argument("--actor", default="cli_operator")
    p_trip.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_recover = sub.add_parser("recover-breaker", help="手动按乐观锁版本号恢复已熔断实验层")
    p_recover.add_argument("--layer", required=True)
    p_recover.add_argument("--expected-version", type=int, required=True)
    p_recover.add_argument("--reason", required=True)
    p_recover.add_argument("--actor", default="cli_operator")
    p_recover.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            output = run_demo_scenario(db_path=args.db)
        elif args.command == "degraded":
            output = run_degraded_scenario()
        elif args.command == "route-request":
            app = create_app(db_path=args.db)
            _, output = app.dispatch(
                "POST",
                "/api/ab/route",
                {
                    "request_id": args.request_id,
                    "driver_id": args.driver,
                    "lane_id": args.lane,
                    "quote_amount": args.quote,
                },
            )
        elif args.command == "evaluate-guardrail":
            app = create_app(db_path=args.db)
            payload = load_json_file(args.input)
            if args.auto_trip:
                payload["auto_trip"] = True
            _, output = app.dispatch("POST", "/api/ab/guardrail", payload)
        elif args.command == "trip-breaker":
            app = create_app(db_path=args.db)
            voucher, broadcast = app.breaker.trip_layer(
                TripCommand(
                    layer_id=args.layer,
                    expected_version=args.expected_version,
                    reason=args.reason,
                    actor=args.actor,
                )
            )
            output = {"voucher": voucher.to_dict(), "invalidation": broadcast.to_dict()}
        elif args.command == "recover-breaker":
            app = create_app(db_path=args.db)
            voucher, broadcast = app.breaker.recover_layer(
                RecoverCommand(
                    layer_id=args.layer,
                    expected_version=args.expected_version,
                    reason=args.reason,
                    actor=args.actor,
                )
            )
            output = {"voucher": voucher.to_dict(), "invalidation": broadcast.to_dict()}
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except FreightABError as exc:
        print(json.dumps(exc.to_payload(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
