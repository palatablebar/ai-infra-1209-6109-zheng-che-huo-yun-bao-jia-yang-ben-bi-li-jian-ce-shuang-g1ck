"""纯标准库 HTTP 诊断与控制服务（含纯内存可测试 dispatch 入口）。"""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .breaker_state_ctl.contracts import RecoverCommand, TripCommand
from .breaker_state_ctl.service import BreakerStateControlService
from .core.ab_wal_store import ABWalStore, FreightABError, load_json_file
from .experiment_journal.service import ExperimentJournalService
from .lane_traffic_hasher.service import LaneTrafficHasherService
from .mutex_slot_alloc.service import MutexSlotAllocatorService
from .noshow_guardrail.contracts import GuardrailPolicy
from .noshow_guardrail.service import NoshowGuardrailService
from .guardrail_replay.contracts import ReplayTimingPolicy
from .guardrail_replay.service import GuardrailReplayService
from .ortho_layer_router.contracts import RouteRequest
from .ortho_layer_router.service import OrthoLayerRouterService
from .srm_chi_detector.contracts import SRMPolicy
from .srm_chi_detector.service import SRMChiDetectorService

DEFAULT_POLICY_REL = Path("configs/ab_guardrail_policy.json")


def _resolve_default_policy_path() -> Path:
    env_path = os.environ.get("FREIGHT_AB_POLICY_PATH")
    if env_path:
        return Path(env_path)
    repo_root = Path(__file__).resolve().parents[2]
    candidate = repo_root / DEFAULT_POLICY_REL
    if candidate.is_file():
        return candidate
    return DEFAULT_POLICY_REL


class FreightBidABApp:
    """编排 7 个独立领域模块的可测试 HTTP 应用容器。"""

    REGISTERED_ROUTES: tuple[dict[str, str], ...] = (
        {"method": "GET", "path": "/healthz", "summary": "服务健康状态与当前路由摘要"},
        {"method": "GET", "path": "/routes", "summary": "已注册接口清单与实验层版本状态"},
        {"method": "POST", "path": "/api/ab/route", "summary": "干线货运报价推荐多层正交分流"},
        {"method": "POST", "path": "/api/ab/guardrail", "summary": "爽约率护栏与 SRM 失配评估"},
        {"method": "POST", "path": "/api/ab/guardrail/replay", "summary": "十万条报价流式回放、时序回切裁决与版本凭证绑定"},
        {"method": "POST", "path": "/api/breaker/trip", "summary": "乐观锁触发实验层熔断并刷新摘要"},
        {"method": "POST", "path": "/api/breaker/recover", "summary": "乐观锁恢复已熔断实验层"},
        {"method": "GET", "path": "/api/ab/journal", "summary": "查询路由裁决单与熔断回切凭证"},
    )

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
    ) -> None:
        resolved_policy_path = Path(policy_path) if policy_path else _resolve_default_policy_path()
        self.policy_data = (
            load_json_file(resolved_policy_path)
            if resolved_policy_path.is_file()
            else {"bucket_space": 10000, "default_layers": []}
        )
        self.store = ABWalStore(db_path)
        default_layers = self.policy_data.get("default_layers", [])
        if default_layers:
            self.store.seed_layers_if_empty(default_layers)

        bucket_space = int(self.policy_data.get("bucket_space", 10000))
        self.hasher = LaneTrafficHasherService(default_bucket_space=bucket_space)
        self.allocator = MutexSlotAllocatorService(total_buckets=bucket_space)
        self.router = OrthoLayerRouterService(hasher=self.hasher, allocator=self.allocator)
        self.guardrail = NoshowGuardrailService(
            policy=GuardrailPolicy.from_dict(self.policy_data.get("guardrail", {}))
        )
        self.replay = GuardrailReplayService(
            policy=ReplayTimingPolicy.from_dict(self.policy_data.get("replay", {}))
        )
        self.srm = SRMChiDetectorService(
            policy=SRMPolicy.from_dict(self.policy_data.get("srm", {}))
        )
        self.journal = ExperimentJournalService(store=self.store)
        self.breaker = BreakerStateControlService(
            store=self.store,
            router_service=self.router,
            allocator_service=self.allocator,
            journal_service=self.journal,
        )

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """无网络依赖的请求分发核心，供 HTTP Handler 与单元测试复用。"""
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        verb = method.upper()
        body = payload or {}

        try:
            if verb == "GET" and path == "/healthz":
                return self._handle_healthz()
            if verb == "GET" and path == "/routes":
                return self._handle_routes()
            if verb == "POST" and path == "/api/ab/route":
                return self._handle_route(body)
            if verb == "POST" and path == "/api/ab/guardrail":
                return self._handle_guardrail(body)
            if verb == "POST" and path == "/api/ab/guardrail/replay":
                return self._handle_guardrail_replay(body)
            if verb == "POST" and path == "/api/breaker/trip":
                return self._handle_trip(body)
            if verb == "POST" and path == "/api/breaker/recover":
                return self._handle_recover(body)
            if verb == "GET" and path == "/api/ab/journal":
                return self._handle_journal(query)
            return 404, {
                "error_code": "ERR_NOT_FOUND",
                "message": f"Route not found: {verb} {path}",
            }
        except FreightABError as exc:
            return exc.status_code, exc.to_payload()
        except (KeyError, TypeError, ValueError) as exc:
            return 400, {
                "error_code": "ERR_INVALID_PAYLOAD",
                "message": str(exc),
            }

    def _handle_healthz(self) -> tuple[int, dict[str, Any]]:
        layers = self.store.list_layers()
        active_count = sum(1 for item in layers if item["state"] == "ACTIVE")
        tripped_count = sum(1 for item in layers if item["state"] == "TRIPPED")
        return 200, {
            "status": "ok",
            "routing_digest": self.store.get_routing_digest(),
            "degraded_storage": self.store.degraded_storage,
            "fallback_reason": self.store.fallback_reason,
            "storage_path": str(self.store.active_path),
            "active_layers": active_count,
            "tripped_layers": tripped_count,
        }

    def _handle_routes(self) -> tuple[int, dict[str, Any]]:
        statuses = [status.to_dict() for status in self.breaker.list_statuses()]
        return 200, {
            "routing_digest": self.store.get_routing_digest(),
            "routes": list(self.REGISTERED_ROUTES),
            "layers": statuses,
        }

    def _handle_route(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        req = RouteRequest(
            request_id=str(body["request_id"]),
            driver_id=str(body["driver_id"]),
            lane_id=str(body["lane_id"]),
            quote_amount=float(body["quote_amount"]),
            layer_ids=tuple(str(x) for x in body.get("layer_ids", [])),
        )
        # 单个事务内原子读取层拓扑与摘要，杜绝并发切版时裁决单摘要与
        # 实际生效版本（state/version）来自两次不同读快照的错位。
        layers, digest = self.store.get_routing_view()
        ticket = self.router.route(req, layers, digest)
        self.journal.record_decision(ticket)
        return 200, ticket.to_dict()

    def _handle_guardrail_replay(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """流式报价护栏回放：平移不变校准、精确比例、时序回切与版本凭证绑定。"""
        layer_id = str(body["layer_id"])
        experiment_id = str(body.get("experiment_id", "exp_dynamic_surge_bid"))
        quotes = body.get("quotes", body.get("records", []))
        if not isinstance(quotes, list):
            raise FreightABError(
                "guardrail replay requires 'quotes' (or 'records') as a list",
                error_code="ERR_INVALID_PAYLOAD",
                status_code=400,
            )
        pre_history = body.get("pre_history", [])
        policy_override = body.get("replay_policy") or body.get("replay") or body.get("policy")
        experiment_start_ts = int(body.get("experiment_start_ts", 0))
        auto_rollback = bool(body.get("auto_rollback", False))
        actor = str(body.get("actor", "replay_monitor"))

        if auto_rollback:
            report, credentials = self.replay.replay_and_rollback(
                self,
                quotes,
                layer_id=layer_id,
                pre_history=pre_history,
                experiment_id=experiment_id,
                experiment_start_ts=experiment_start_ts,
                policy_override=policy_override,
                actor=actor,
            )
            return 200, {
                "layer_id": layer_id,
                "experiment_id": experiment_id,
                "routing_digest": self.store.get_routing_digest(),
                "report": report.to_dict(),
                "credentials": [cred.to_dict() for cred in credentials],
            }

        report = self.replay.replay(
            quotes,
            pre_history=pre_history,
            layer_id=layer_id,
            experiment_id=experiment_id,
            experiment_start_ts=experiment_start_ts,
            policy_override=policy_override,
            score_shift_applied=body.get("score_shift_applied"),
        )
        return 200, {
            "layer_id": layer_id,
            "experiment_id": experiment_id,
            "routing_digest": self.store.get_routing_digest(),
            "report": report.to_dict(),
        }

    def _handle_guardrail(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        layer_id = str(body["layer_id"])
        experiment_id = str(body.get("experiment_id", "unknown_exp"))
        guardrail_eval = None
        srm_eval = None

        if "control_samples" in body and "treatment_samples" in body:
            guardrail_eval = self.guardrail.evaluate(
                layer_id=layer_id,
                experiment_id=experiment_id,
                experiment_start_ts=int(body.get("experiment_start_ts", 0)),
                pre_history=body.get("pre_history", []),
                control_samples=body.get("control_samples", []),
                treatment_samples=body.get("treatment_samples", []),
                policy_override=body.get("guardrail_policy"),
                strict_temporal_guard=bool(body.get("strict_temporal_guard", True)),
            )

        if "expected_ratios" in body and "observed_counts" in body:
            srm_eval = self.srm.detect(
                layer_id=layer_id,
                expected_ratios=body["expected_ratios"],
                observed_counts=body["observed_counts"],
                override_log_likelihoods=body.get("override_log_likelihoods"),
                policy_override=body.get("srm_policy"),
            )

        if guardrail_eval is None and srm_eval is None:
            raise FreightABError(
                "Provide guardrail samples and/or expected_ratios + observed_counts for SRM check"
            )

        auto_trip = bool(body.get("auto_trip", False))
        voucher = None
        broadcast = None
        if auto_trip:
            decision, voucher, broadcast = self.breaker.evaluate_and_maybe_trip(
                layer_id=layer_id,
                guardrail=guardrail_eval,
                srm=srm_eval,
                actor=str(body.get("actor", "api_guardrail")),
            )
            should_trip = decision.should_trip
            trip_reasons = list(decision.reasons)
        else:
            should_trip = bool(
                (guardrail_eval and guardrail_eval.should_trip)
                or (srm_eval and srm_eval.should_trip)
            )
            trip_reasons = []
            if guardrail_eval and guardrail_eval.should_trip:
                trip_reasons.extend(guardrail_eval.breach_reasons)
            if srm_eval and srm_eval.should_trip:
                trip_reasons.append(f"srm_severe:{srm_eval.risk_level}")

        result: dict[str, Any] = {
            "layer_id": layer_id,
            "experiment_id": experiment_id,
            "should_trip": should_trip,
            "trip_reasons": trip_reasons,
            "routing_digest": self.store.get_routing_digest(),
        }
        if guardrail_eval is not None:
            result["guardrail"] = guardrail_eval.to_dict()
        if srm_eval is not None:
            result["srm"] = srm_eval.to_dict()
        if voucher is not None:
            result["voucher"] = voucher.to_dict()
        if broadcast is not None:
            result["invalidation"] = broadcast.to_dict()
        return 200, result

    def _handle_trip(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        cmd = TripCommand(
            layer_id=str(body["layer_id"]),
            expected_version=int(body["expected_version"]),
            reason=str(body["reason"]),
            actor=str(body.get("actor", "api_operator")),
            tripped_experiments=tuple(str(x) for x in body.get("tripped_experiments", [])),
            trigger_metrics=dict(body.get("trigger_metrics", {})),
        )
        voucher, broadcast = self.breaker.trip_layer(cmd)
        return 200, {
            "voucher": voucher.to_dict(),
            "invalidation": broadcast.to_dict(),
        }

    def _handle_recover(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        cmd = RecoverCommand(
            layer_id=str(body["layer_id"]),
            expected_version=int(body["expected_version"]),
            reason=str(body["reason"]),
            actor=str(body.get("actor", "api_operator")),
        )
        voucher, broadcast = self.breaker.recover_layer(cmd)
        return 200, {
            "voucher": voucher.to_dict(),
            "invalidation": broadcast.to_dict(),
        }

    def _handle_journal(self, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        limit = int(query.get("limit", ["20"])[0])
        kind = str(query.get("kind", ["all"])[0])
        digest_filter = query.get("digest", [None])[0]
        snapshot = self.journal.query_journal(limit=limit, kind=kind, digest_filter=digest_filter)
        return 200, snapshot.to_dict()


def create_app(
    db_path: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> FreightBidABApp:
    resolved_db = db_path or os.environ.get("FREIGHT_AB_DB_PATH", "./data/freight_bid_ab.sqlite3")
    return FreightBidABApp(db_path=resolved_db, policy_path=policy_path)


def build_http_server(
    app: FreightBidABApp,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    class RequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status_code, data = app.dispatch("GET", self.path)
            self._send_json(status_code, data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except json.JSONDecodeError as exc:
                self._send_json(
                    400,
                    {"error_code": "ERR_INVALID_PAYLOAD", "message": f"Invalid JSON: {exc}"},
                )
                return
            if not isinstance(body, dict):
                self._send_json(
                    400,
                    {"error_code": "ERR_INVALID_PAYLOAD", "message": "JSON root must be an object"},
                )
                return
            status_code, data = app.dispatch("POST", self.path, body)
            self._send_json(status_code, data)

        def log_message(self, format: str, *args: object) -> None:
            return

    return ThreadingHTTPServer((host, port), RequestHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="freight_bid_ab HTTP server")
    parser.add_argument("--host", default=os.environ.get("FREIGHT_AB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("FREIGHT_AB_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("FREIGHT_AB_DB_PATH", "./data/freight_bid_ab.sqlite3"))
    parser.add_argument("--policy", default=os.environ.get("FREIGHT_AB_POLICY_PATH"))
    args = parser.parse_args(argv)

    app = create_app(db_path=args.db, policy_path=args.policy)
    server = build_http_server(app, host=args.host, port=args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
