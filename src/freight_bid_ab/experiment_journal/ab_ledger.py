"""正交分流裁决单、熔断回切凭证落库、摘要一致性校验与原子快照导出实现。"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from ..core.ab_wal_store import ABWalStore, atomic_write_json, utc_now_iso
from ..noshow_guardrail.contracts import GuardrailEvaluation
from ..ortho_layer_router.contracts import RoutingDecisionTicket
from ..srm_chi_detector.contracts import SRMResult
from .contracts import BreakerVoucher, JournalQuery, JournalSnapshot


def build_breaker_voucher(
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
) -> BreakerVoucher:
    """构造带唯一凭证号与当前 routing_digest 绑定的熔断/恢复凭证。"""
    prefix = "VCH-TRP" if action.upper() == "TRIP" else "VCH-RCV"
    voucher_id = f"{prefix}-{uuid.uuid4().hex[:10].upper()}"
    return BreakerVoucher(
        voucher_id=voucher_id,
        layer_id=layer_id,
        action=action.upper(),
        from_state=from_state,
        to_state=to_state,
        previous_version=previous_version,
        new_version=new_version,
        routing_digest=routing_digest,
        reason=reason,
        actor=actor,
        trigger_metrics=dict(trigger_metrics or {}),
        invalidated_modules=tuple(invalidated_modules),
        created_at=utc_now_iso(),
    )


def summarize_trigger_context(
    guardrail: GuardrailEvaluation | None = None,
    srm: SRMResult | None = None,
) -> dict[str, Any]:
    """抽取爽约率护栏与 SRM 检验关键触发证据，供写入熔断回切凭证。"""
    summary: dict[str, Any] = {}
    if guardrail is not None:
        summary["guardrail"] = {
            "experiment_id": guardrail.experiment_id,
            "noshow_rate_delta": round(guardrail.noshow_rate_delta, 6),
            "cuped_noshow_delta": round(guardrail.cuped_noshow_delta, 6),
            "deal_rate_delta": round(guardrail.deal_rate_delta, 6),
            "z_score": round(guardrail.z_score, 6),
            "severity": guardrail.severity,
            "breach_reasons": list(guardrail.breach_reasons),
        }
    if srm is not None:
        summary["srm"] = {
            "chi_square": round(srm.chi_square, 6),
            "p_value": float(f"{srm.p_value:.12g}"),
            "severe_posterior_risk": round(srm.severe_posterior_risk, 8),
            "risk_level": srm.risk_level,
        }
    return summary


def persist_decision_ticket(store: ABWalStore, ticket: RoutingDecisionTicket) -> dict[str, Any]:
    payload = ticket.to_dict()
    store.insert_decision(payload)
    return payload


def persist_breaker_voucher(store: ABWalStore, voucher: BreakerVoucher) -> dict[str, Any]:
    payload = voucher.to_dict()
    store.insert_voucher(payload)
    return payload


def assemble_journal_snapshot(
    store: ABWalStore,
    query: JournalQuery,
    current_digest: str,
) -> JournalSnapshot:
    decisions: list[dict[str, Any]] = []
    vouchers: list[dict[str, Any]] = []

    if query.kind in {"all", "decision"}:
        raw_decisions = store.fetch_recent_decisions(limit=query.limit)
        if query.digest_filter:
            decisions = [
                row for row in raw_decisions if row.get("routing_digest") == query.digest_filter
            ]
        else:
            decisions = raw_decisions

    if query.kind in {"all", "voucher"}:
        raw_vouchers = store.fetch_recent_vouchers(limit=query.limit)
        if query.digest_filter:
            vouchers = [
                row for row in raw_vouchers if row.get("routing_digest") == query.digest_filter
            ]
        else:
            vouchers = raw_vouchers

    return JournalSnapshot(
        routing_digest=current_digest,
        degraded_storage=store.degraded_storage,
        decision_count=len(decisions),
        voucher_count=len(vouchers),
        decisions=tuple(decisions),
        vouchers=tuple(vouchers),
        exported_at=utc_now_iso(),
    )


def export_journal_atomically(
    snapshot: JournalSnapshot,
    export_path: str | Path,
) -> Path:
    return atomic_write_json(export_path, snapshot.to_dict())
