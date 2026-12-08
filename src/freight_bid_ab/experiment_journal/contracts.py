"""实验审计台账与熔断回切凭证公开数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class BreakerVoucher:
    """实验层熔断或恢复操作生成的路由摘要绑定凭证。"""

    voucher_id: str
    layer_id: str
    action: str
    from_state: str
    to_state: str
    previous_version: int
    new_version: int
    routing_digest: str
    reason: str
    actor: str
    trigger_metrics: dict[str, Any] = field(default_factory=dict)
    invalidated_modules: tuple[str, ...] = field(default_factory=tuple)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "layer_id": self.layer_id,
            "action": self.action,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "routing_digest": self.routing_digest,
            "reason": self.reason,
            "actor": self.actor,
            "trigger_metrics": dict(self.trigger_metrics),
            "invalidated_modules": list(self.invalidated_modules),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class JournalQuery:
    """审计台账查询过滤条件。"""

    limit: int = 20
    kind: str = "all"
    digest_filter: str | None = None

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("Journal query limit must be >= 1")
        if self.kind not in {"all", "decision", "voucher"}:
            raise ValueError(f"Unsupported journal query kind: {self.kind}")


@dataclass(frozen=True)
class JournalSnapshot:
    """绑定当前 routing_digest 的台账视图快照。"""

    routing_digest: str
    degraded_storage: bool
    decision_count: int
    voucher_count: int
    decisions: tuple[dict[str, Any], ...]
    vouchers: tuple[dict[str, Any], ...]
    exported_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "routing_digest": self.routing_digest,
            "degraded_storage": self.degraded_storage,
            "decision_count": self.decision_count,
            "voucher_count": self.voucher_count,
            "decisions": list(self.decisions),
            "vouchers": list(self.vouchers),
            "exported_at": self.exported_at,
        }
