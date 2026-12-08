"""审计台账服务门面与 routing_digest 感知视图缓存。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.ab_wal_store import ABWalStore
from ..noshow_guardrail.contracts import GuardrailEvaluation
from ..ortho_layer_router.contracts import RoutingDecisionTicket
from ..srm_chi_detector.contracts import SRMResult
from .ab_ledger import (
    assemble_journal_snapshot,
    build_breaker_voucher,
    export_journal_atomically,
    persist_breaker_voucher,
    persist_decision_ticket,
    summarize_trigger_context,
)
from .contracts import BreakerVoucher, JournalQuery, JournalSnapshot


class ExperimentJournalService:
    """负责记录裁决单与熔断回切凭证，并在 routing_digest 变更时失效台账视图缓存。"""

    def __init__(self, store: ABWalStore) -> None:
        self.store = store
        self._cached_digest: str = store.get_routing_digest()
        self._snapshot_cache: dict[tuple[int, str, str | None], JournalSnapshot] = {}
        self.invalidation_count: int = 0

    @property
    def cached_digest(self) -> str:
        return self._cached_digest

    @property
    def cached_view_count(self) -> int:
        return len(self._snapshot_cache)

    def invalidate_on_digest_change(self, new_digest: str) -> bool:
        """响应控制面摘要刷新事件，清理绑定旧 routing_digest 的视图缓存。"""
        if new_digest != self._cached_digest:
            self._snapshot_cache.clear()
            self._cached_digest = new_digest
            self.invalidation_count += 1
            return True
        return False

    def record_decision(self, ticket: RoutingDecisionTicket) -> dict[str, Any]:
        payload = persist_decision_ticket(self.store, ticket)
        self._snapshot_cache.clear()
        return payload

    def create_and_record_voucher(
        self,
        layer_id: str,
        action: str,
        from_state: str,
        to_state: str,
        previous_version: int,
        new_version: int,
        routing_digest: str,
        reason: str,
        actor: str,
        trigger_metrics: dict[str, Any] | None = None,
        invalidated_modules: list[str] | tuple[str, ...] = (),
        guardrail: GuardrailEvaluation | None = None,
        srm: SRMResult | None = None,
    ) -> BreakerVoucher:
        merged_metrics = dict(trigger_metrics or {})
        context = summarize_trigger_context(guardrail=guardrail, srm=srm)
        if context:
            merged_metrics.update(context)
        voucher = build_breaker_voucher(
            layer_id=layer_id,
            action=action,
            from_state=from_state,
            to_state=to_state,
            previous_version=previous_version,
            new_version=new_version,
            routing_digest=routing_digest,
            reason=reason,
            actor=actor,
            trigger_metrics=merged_metrics,
            invalidated_modules=invalidated_modules,
        )
        persist_breaker_voucher(self.store, voucher)
        self._snapshot_cache.clear()
        return voucher

    def query_journal(
        self,
        limit: int = 20,
        kind: str = "all",
        digest_filter: str | None = None,
    ) -> JournalSnapshot:
        current_digest = self.store.get_routing_digest()
        if current_digest != self._cached_digest:
            self.invalidate_on_digest_change(current_digest)
        cache_key = (limit, kind, digest_filter)
        cached = self._snapshot_cache.get(cache_key)
        if cached is not None and cached.routing_digest == current_digest:
            return cached
        query = JournalQuery(limit=limit, kind=kind, digest_filter=digest_filter)
        snapshot = assemble_journal_snapshot(self.store, query, current_digest)
        self._snapshot_cache[cache_key] = snapshot
        return snapshot

    def export_snapshot(self, export_path: str | Path, limit: int = 100) -> Path:
        snapshot = self.query_journal(limit=limit, kind="all")
        return export_journal_atomically(snapshot, export_path)
