"""freight_bid_ab 命令行工具：提供 demo、degraded、分流、护栏评估与熔断操作。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from .breaker_state_ctl.contracts import RecoverCommand, TripCommand
from .core.ab_wal_store import FreightABError, atomic_write_json, load_json_file
from .noshow_guardrail.contracts import ExposureOutcome, PrePeriodRecord, TemporalLeakageError
from .ortho_layer_router.contracts import CyclicDependencyError, LayerTopology, RouteRequest
from .server import FreightBidABApp, build_http_server, create_app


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


def _load_replay_input(input_path: str | Path) -> tuple[Any, list[dict[str, Any]], dict[str, Any] | None]:
    """加载回放输入：支持 JSONL 流式生成器、裸列表 JSON 与含 quotes 的请求 JSON。"""
    path = Path(input_path)
    if not path.exists():
        raise FreightABError(f"Replay input file not found: {path}", error_code="ERR_INVALID_PAYLOAD", status_code=400)
    if path.suffix.lower() == ".jsonl":
        def _jsonl_gen() -> Any:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if line:
                        yield json.loads(line)
        return _jsonl_gen(), [], None
    payload = load_json_file(path)
    if isinstance(payload, list):
        return iter(payload), [], None
    if not isinstance(payload, dict):
        raise FreightABError("Replay input JSON root must be an object or a list", error_code="ERR_INVALID_PAYLOAD", status_code=400)
    quotes = payload.get("quotes") or payload.get("records") or []
    pre_history = payload.get("pre_history") or []
    inline_policy = payload.get("replay_policy") or payload.get("replay") or payload.get("policy")
    return iter(quotes), list(pre_history), (inline_policy if isinstance(inline_policy, dict) else None)


def _parse_shift(shift: str | None) -> int | float | None:
    if shift is None:
        return None
    text = str(shift).strip()
    try:
        if text.lstrip("-").isdigit():
            return int(text)
        return float(text)
    except ValueError as exc:
        raise FreightABError(f"Invalid --shift value: {shift!r}", error_code="ERR_INVALID_PAYLOAD", status_code=400) from exc


def _shifted_record_stream(records: Any, shift_value: int | float) -> Any:
    score_keys = ("payout_score", "score", "claim_score", "historical_score", "history_score")

    def _gen() -> Any:
        for record in records:
            if isinstance(record, dict):
                for key in score_keys:
                    value = record.get(key)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        record[key] = value + shift_value
            yield record

    return _gen()


def _shift_pre_history(pre_history: list[dict[str, Any]], shift_value: int | float) -> list[dict[str, Any]]:
    shifted: list[dict[str, Any]] = []
    score_keys = ("payout_score", "score", "claim_score", "historical_score", "pre_noshow_rate")
    for record in pre_history:
        if isinstance(record, dict):
            record = dict(record)
            for key in score_keys:
                value = record.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    record[key] = value + shift_value
        shifted.append(record)
    return shifted


def _build_replay_policy(args: argparse.Namespace) -> Any:
    from .guardrail_replay.contracts import ReplayTimingPolicy

    base: dict[str, Any] = {}
    config_path = _repo_root() / "configs" / "ab_guardrail_policy.json"
    if config_path.is_file():
        base = (load_json_file(config_path) or {}).get("replay", {}) or {}
    if getattr(args, "policy", None):
        policy_path = Path(args.policy)
        if not policy_path.is_absolute():
            policy_path = Path.cwd() / policy_path
        base.update(load_json_file(policy_path))
    if getattr(args, "window_size", None) is not None:
        base["window_size"] = args.window_size
    if getattr(args, "consecutive_windows", None) is not None:
        base["consecutive_breach_windows"] = args.consecutive_windows
    if getattr(args, "remote_grace", None) is not None:
        base["remote_grace_windows"] = args.remote_grace
    return ReplayTimingPolicy.from_dict(base)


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

    p_replay = sub.add_parser("replay", help="流式回放报价护栏（平移不变校准/精确比例/时序回切）")
    p_replay.add_argument("--input", required=True, help="JSON（含 quotes/pre_history）或 JSONL 报价流水路径")
    p_replay.add_argument("--output", default=None, help="可选：把回放报告原子写入该 JSON 路径")
    p_replay.add_argument("--layer", default="layer_quote_pricing")
    p_replay.add_argument("--experiment", default="exp_dynamic_surge_bid")
    p_replay.add_argument("--start-ts", type=int, default=0)
    p_replay.add_argument("--policy", default=None, help="可选回放时序策略 JSON 文件")
    p_replay.add_argument("--window-size", type=int, default=None)
    p_replay.add_argument("--consecutive-windows", type=int, default=None)
    p_replay.add_argument("--remote-grace", type=int, default=None)
    p_replay.add_argument("--shift", default=None, help="对历史/报价赔付分整体加性抬高（如 1000000000000）")
    p_replay.add_argument("--auto-rollback", action="store_true", help="护栏判定回切时经并发协调器签发版本绑定凭证")
    p_replay.add_argument("--actor", default="cli_replay")
    p_replay.add_argument("--db", default="./data/freight_bid_ab.sqlite3")

    p_bench = sub.add_parser("bench", help="十万条报价流式回放压测与额外峰值内存评估（预算 8MiB）")
    p_bench.add_argument("--quotes", type=int, default=100_000)
    p_bench.add_argument("--lanes", type=int, default=12)
    p_bench.add_argument("--window-size", type=int, default=1000)
    p_bench.add_argument("--budget-mib", type=float, default=8.0)

    sub.add_parser(
        "fault-replay",
        aliases=["fuzz"],
        help="对抗演练：分值平移不变/极端比例/8MiB 内存/偏远新线时序/并发凭证绑定",
    ).add_argument("--db", default=None)

    p_run = sub.add_parser("run", help="启动 HTTP 诊断与控制服务（等价于 python -m freight_bid_ab.server）")
    p_run.add_argument("--host", default=os.environ.get("FREIGHT_AB_HOST", "0.0.0.0"))
    p_run.add_argument("--port", type=int, default=int(os.environ.get("FREIGHT_AB_PORT", "8000")))
    p_run.add_argument("--db", default=os.environ.get("FREIGHT_AB_DB_PATH", "./data/freight_bid_ab.sqlite3"))
    p_run.add_argument("--policy", default=os.environ.get("FREIGHT_AB_POLICY_PATH"))

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    exit_code = 0
    output: dict[str, Any] = {}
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
        elif args.command == "replay":
            from .guardrail_replay.service import GuardrailReplayService

            records, pre_history, inline_policy = _load_replay_input(args.input)
            policy = _build_replay_policy(args)
            if inline_policy is not None:
                from .guardrail_replay.contracts import ReplayTimingPolicy

                policy = ReplayTimingPolicy.from_dict(inline_policy)
            shift_value = _parse_shift(args.shift)
            if shift_value is not None:
                records = _shifted_record_stream(records, shift_value)
                pre_history = _shift_pre_history(pre_history, shift_value)

            if args.auto_rollback:
                app = create_app(db_path=args.db)
                report, credentials = app.replay.replay_and_rollback(
                    app,
                    records,
                    layer_id=args.layer,
                    pre_history=pre_history,
                    experiment_id=args.experiment,
                    experiment_start_ts=args.start_ts,
                    policy_override=policy,
                    actor=args.actor,
                )
                output = {
                    "mode": "replay",
                    "shift_applied": shift_value,
                    "report": report.to_dict(),
                    "credentials": [cred.to_dict() for cred in credentials],
                }
            else:
                replay_svc = GuardrailReplayService(policy=policy)
                report = replay_svc.replay(
                    records,
                    pre_history=pre_history,
                    layer_id=args.layer,
                    experiment_id=args.experiment,
                    experiment_start_ts=args.start_ts,
                    score_shift_applied=shift_value,
                )
                output = {"mode": "replay", "shift_applied": shift_value, "report": report.to_dict()}
            if args.output:
                written = atomic_write_json(args.output, output)
                output["written_to"] = str(written)
        elif args.command == "bench":
            from .guardrail_replay.cli_scenarios import run_bench

            output = run_bench(
                n=args.quotes,
                lanes=args.lanes,
                window_size=args.window_size,
                budget_bytes=int(args.budget_mib * 1024 * 1024),
            )
            exit_code = 0 if output["within_memory_budget"] else 1
        elif args.command in ("fault-replay", "fuzz"):
            from .guardrail_replay.cli_scenarios import run_fault_replay_suite

            output = run_fault_replay_suite(db_path=args.db)
            exit_code = 0 if output["ok"] else 1
        elif args.command == "run":
            app = create_app(db_path=args.db, policy_path=args.policy)
            httpd = build_http_server(app, host=args.host, port=args.port)
            print(
                json.dumps(
                    {
                        "mode": "run",
                        "host": args.host,
                        "port": args.port,
                        "storage_path": str(app.store.active_path),
                        "routing_digest": app.store.get_routing_digest(),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                httpd.server_close()
            return 0
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except FreightABError as exc:
        print(json.dumps(exc.to_payload(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
