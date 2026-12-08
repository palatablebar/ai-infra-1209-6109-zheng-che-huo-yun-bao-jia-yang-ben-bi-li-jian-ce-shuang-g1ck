"""并发切版下的回切凭证—实际生效版本绑定与校验。

核心保证：

1. 路由视图通过 ``ABWalStore.get_routing_view()`` 在单个事务内原子读取
   ``(layers, digest)``，裁决单/凭证看到的版本与摘要来自同一提交；
2. 每条线路（实验层）一把进程内锁，``读取原子视图 -> CAS 状态迁移 ->
   广播失效 -> 落凭证`` 串行化，配合 SQLite ``BEGIN IMMEDIATE`` 版本 CAS，
   并发切版时不会出现两张凭证指向同一版本、或凭证摘要与生效拓扑不一致；
3. 每次迁移在同一事务写入 ``layer_version_bindings``，
   :meth:`RollbackCredential.verify` 用它证明凭证的
   ``(new_version, to_state, routing_digest)`` 就是该版本实际提交的内容；
4. CAS 冲突/并发已熔断时按最新原子视图处理：重试或返回已生效绑定，
   绝不签发与实际版本对不上的凭证。

注意：回放按线路（lane）产出时机裁决，而熔断/回切的作用域是实验层
（layer，即实际生效的报价版本）。回放服务把任意 ``ROLLBACK`` 决策通过
sink 交给本协调器，并显式指定目标 ``layer_id``。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..breaker_state_ctl.contracts import TripCommand
from ..breaker_state_ctl.service import BreakerStateControlService
from ..core.ab_wal_store import (
    ABWalStore,
    InvalidTransitionError,
    LayerNotFoundError,
    StaleVersionError,
)
from ..experiment_journal.contracts import BreakerVoucher
from .contracts import RollbackDecision


@dataclass(frozen=True)
class RollbackCredential:
    """回切凭证与实际生效报价版本之间的强绑定凭据。"""

    credential_id: str
    layer_id: str
    decision_id: str | None
    evaluated_version: int
    action: str
    from_state: str
    to_state: str
    previous_version: int
    effective_version: int
    routing_digest: str
    voucher_id: str
    reason: str
    actor: str
    issued_order: int
    binding_ok: bool = False
    binding_detail: dict[str, Any] = field(default_factory=dict)

    def matches_effective_version(self, store: ABWalStore) -> bool:
        """校验凭证绑定的版本/状态/摘要与版本落账记录完全一致。"""
        binding = store.get_version_binding(self.layer_id, self.effective_version)
        if binding is None:
            return False
        return (
            int(binding["version"]) == self.effective_version
            and int(binding["previous_version"]) == self.previous_version
            and str(binding["state"]) == self.to_state
            and str(binding["routing_digest"]) == self.routing_digest
        )

    def verify(self, store: ABWalStore) -> "RollbackCredential":
        detail: dict[str, Any] = {
            "binding_row": store.get_version_binding(self.layer_id, self.effective_version),
            "current_layer": None,
            "current_digest_matches": False,
        }
        try:
            current = store.get_layer(self.layer_id)
            detail["current_layer"] = {"version": current["version"], "state": current["state"]}
            detail["current_digest_matches"] = store.get_routing_digest() == self.routing_digest
        except Exception as exc:  # 层缺失等
            detail["current_error"] = str(exc)
        object.__setattr__(self, "binding_detail", detail)
        object.__setattr__(self, "binding_ok", self.matches_effective_version(store))
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "credential_id": self.credential_id,
            "layer_id": self.layer_id,
            "decision_id": self.decision_id,
            "evaluated_version": self.evaluated_version,
            "action": self.action,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "previous_version": self.previous_version,
            "effective_version": self.effective_version,
            "routing_digest": self.routing_digest,
            "voucher_id": self.voucher_id,
            "reason": self.reason,
            "actor": self.actor,
            "issued_order": self.issued_order,
            "binding_ok": self.binding_ok,
            "binding_detail": self.binding_detail,
        }


class ConcurrentRollbackCoordinator:
    """把回放裁决的 ``ROLLBACK`` 决策安全兑现为版本绑定的熔断凭证。"""

    def __init__(
        self,
        store: ABWalStore,
        breaker: BreakerStateControlService,
        *,
        max_cas_retries: int = 8,
    ) -> None:
        self.store = store
        self.breaker = breaker
        self.max_cas_retries = max_cas_retries
        self._layer_locks_guard = threading.Lock()
        self._layer_locks: dict[str, threading.Lock] = {}
        self._global_order = 0
        self._order_lock = threading.Lock()
        self.credentials: list[RollbackCredential] = []
        self._credentials_by_layer: dict[str, list[RollbackCredential]] = {}

    @classmethod
    def from_app(cls, app: Any) -> "ConcurrentRollbackCoordinator":
        return cls(store=app.store, breaker=app.breaker)

    def _layer_lock(self, layer_id: str) -> threading.Lock:
        with self._layer_locks_guard:
            lock = self._layer_locks.get(layer_id)
            if lock is None:
                lock = threading.Lock()
                self._layer_locks[layer_id] = lock
            return lock

    def _next_order(self) -> int:
        with self._order_lock:
            self._global_order += 1
            return self._global_order

    def credentials_for(self, layer_id: str) -> tuple[RollbackCredential, ...]:
        return tuple(self._credentials_by_layer.get(layer_id, ()))

    def verify_all(self) -> list[RollbackCredential]:
        return [cred.verify(self.store) for cred in self.credentials]

    def make_sink(self, layer_id: str, *, actor: str = "guardrail_replay") -> CallableSink:
        """生成供 :class:`GuardrailReplayer` 使用的 ``rollback_sink``。"""

        def sink(decision: RollbackDecision, _evidence: Any) -> RollbackCredential:
            return self.issue_rollback(
                layer_id,
                decision=decision,
                actor=actor,
                reason=f"replay_rollback:{decision.lane_id}:{decision.reason[:180]}",
                trigger_metrics=decision.evidence,
            )

        return sink  # type: ignore[return-value]

    def issue_rollback(
        self,
        layer_id: str,
        *,
        decision: RollbackDecision | None = None,
        actor: str = "guardrail_replay",
        reason: str = "guardrail_replay_rollback",
        trigger_metrics: dict[str, Any] | None = None,
    ) -> RollbackCredential:
        """并发安全地对指定层执行一次熔断切版，并返回强绑定凭证。

        同一层的调用被进程内锁串行化；跨线程/跨进程的陈旧 CAS 由存储层
        ``StaleVersionError`` 与重试循环兜底。若层已处于 TRIPPED，返回该层
        最新一条已验证绑定凭证（幂等），不重复切版。
        """
        lock = self._layer_lock(layer_id)
        with lock:
            last_error: Exception | None = None
            current_version = 1
            for _attempt in range(self.max_cas_retries + 1):
                layers, digest = self.store.get_routing_view()
                row = next((item for item in layers if item["layer_id"] == layer_id), None)
                if row is None:
                    raise LayerNotFoundError(layer_id)
                current_version = int(row["version"])
                current_state = str(row["state"])

                if current_state == "TRIPPED":
                    existing = self._latest_verified(layer_id)
                    if existing is not None:
                        return existing
                    return self._binding_credential_from_row(
                        row=row,
                        digest=digest,
                        decision=decision,
                        actor=actor,
                        reason=reason,
                    )

                cmd = TripCommand(
                    layer_id=layer_id,
                    expected_version=current_version,
                    reason=reason,
                    actor=actor,
                    trigger_metrics=dict(trigger_metrics or {}),
                )
                try:
                    voucher, _broadcast = self.breaker.trip_layer(cmd)
                except StaleVersionError as exc:
                    last_error = exc
                    continue
                except InvalidTransitionError as exc:
                    # 并发方已完成 ACTIVE->TRIPPED：下一轮走 TRIPPED 幂等分支
                    last_error = exc
                    continue

                credential = self._credential_from_voucher(
                    voucher=voucher,
                    evaluated_version=current_version,
                    decision=decision,
                    actor=actor,
                )
                credential.verify(self.store)
                self._remember(credential)
                return credential

            raise StaleVersionError(layer_id, current_version, current_version) if last_error is None else last_error

    def _latest_verified(self, layer_id: str) -> RollbackCredential | None:
        creds = self._credentials_by_layer.get(layer_id)
        if not creds:
            return None
        latest = creds[-1]
        latest.verify(self.store)
        return latest if latest.binding_ok else None

    def _credential_from_voucher(
        self,
        *,
        voucher: BreakerVoucher,
        evaluated_version: int,
        decision: RollbackDecision | None,
        actor: str,
    ) -> RollbackCredential:
        return RollbackCredential(
            credential_id=f"RBC-{uuid.uuid4().hex[:12].upper()}",
            layer_id=voucher.layer_id,
            decision_id=decision.decision_id if decision else None,
            evaluated_version=evaluated_version,
            action=voucher.action,
            from_state=voucher.from_state,
            to_state=voucher.to_state,
            previous_version=voucher.previous_version,
            effective_version=voucher.new_version,
            routing_digest=voucher.routing_digest,
            voucher_id=voucher.voucher_id,
            reason=voucher.reason,
            actor=actor,
            issued_order=self._next_order(),
        )

    def _binding_credential_from_row(
        self,
        *,
        row: dict[str, Any],
        digest: str,
        decision: RollbackDecision | None,
        actor: str,
        reason: str,
    ) -> RollbackCredential:
        binding = self.store.get_version_binding(row["layer_id"], int(row["version"]))
        prev_version = int(binding["previous_version"]) if binding else max(1, int(row["version"]) - 1)
        bound_digest = str(binding["routing_digest"]) if binding else digest
        cred = RollbackCredential(
            credential_id=f"RBC-{uuid.uuid4().hex[:12].upper()}",
            layer_id=row["layer_id"],
            decision_id=decision.decision_id if decision else None,
            evaluated_version=int(row["version"]),
            action="TRIP",
            from_state="ACTIVE",
            to_state=str(row["state"]),
            previous_version=prev_version,
            effective_version=int(row["version"]),
            routing_digest=bound_digest,
            voucher_id=f"EXISTING-V{row['version']}",
            reason=reason,
            actor=actor,
            issued_order=self._next_order(),
        )
        cred.verify(self.store)
        self._remember(cred)
        return cred

    def _remember(self, credential: RollbackCredential) -> None:
        self.credentials.append(credential)
        self._credentials_by_layer.setdefault(credential.layer_id, []).append(credential)


# 类型别名（sink 签名）
CallableSink = Any


def verify_voucher_binding(store: ABWalStore, voucher: BreakerVoucher | dict[str, Any]) -> dict[str, Any]:
    """独立校验任意回切凭证与版本落账绑定是否一致（供 HTTP/测试/审计调用）。"""
    data = voucher.to_dict() if hasattr(voucher, "to_dict") else dict(voucher)
    layer_id = str(data["layer_id"])
    new_version = int(data["new_version"])
    binding = store.get_version_binding(layer_id, new_version)
    binding_ok = bool(
        binding is not None
        and str(binding["state"]) == str(data["to_state"])
        and str(binding["routing_digest"]) == str(data["routing_digest"])
        and int(binding["previous_version"]) == int(data["previous_version"])
    )
    current = store.get_layer(layer_id)
    return {
        "voucher_id": data.get("voucher_id"),
        "layer_id": layer_id,
        "voucher_version": new_version,
        "voucher_digest": data["routing_digest"],
        "binding_ok": binding_ok,
        "binding_row": binding,
        "current_version": int(current["version"]),
        "current_state": current["state"],
        "current_digest_matches_voucher": store.get_routing_digest() == data["routing_digest"],
    }
