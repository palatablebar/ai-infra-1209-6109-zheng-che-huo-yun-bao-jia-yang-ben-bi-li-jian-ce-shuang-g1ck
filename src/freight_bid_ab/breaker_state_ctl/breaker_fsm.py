"""SQLite WAL 乐观锁熔断状态机迁移逻辑与综合熔断策略判断实现。"""

from __future__ import annotations

from typing import Any

from ..core.ab_wal_store import ABWalStore, InvalidTransitionError
from ..noshow_guardrail.contracts import GuardrailEvaluation
from ..srm_chi_detector.contracts import SRMResult
from .contracts import AutoTripDecision, BreakerStatus, RecoverCommand, TripCommand

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "ACTIVE": {"TRIPPED"},
    "TRIPPED": {"ACTIVE"},
}


def validate_state_transition(layer_id: str, from_state: str, to_state: str) -> None:
    allowed = ALLOWED_TRANSITIONS.get(from_state, set())
    if to_state not in allowed:
        raise InvalidTransitionError(layer_id, from_state, to_state)


def execute_trip_transition(store: ABWalStore, command: TripCommand) -> dict[str, Any]:
    """在 WAL BEGIN IMMEDIATE 乐观锁下将实验层从 ACTIVE 原子切换为 TRIPPED。"""
    current = store.get_layer(command.layer_id)
    if current["state"] != "ACTIVE" and int(current["version"]) == command.expected_version:
        validate_state_transition(command.layer_id, current["state"], "TRIPPED")
    return store.transition_layer_state(
        layer_id=command.layer_id,
        expected_version=command.expected_version,
        target_state="TRIPPED",
        reason=command.reason,
        actor=command.actor,
        tripped_experiments=list(command.tripped_experiments),
    )


def execute_recover_transition(store: ABWalStore, command: RecoverCommand) -> dict[str, Any]:
    """在 WAL BEGIN IMMEDIATE 乐观锁下将已熔断实验层原子恢复为 ACTIVE。"""
    current = store.get_layer(command.layer_id)
    if current["state"] != "TRIPPED" and int(current["version"]) == command.expected_version:
        validate_state_transition(command.layer_id, current["state"], "ACTIVE")
    return store.transition_layer_state(
        layer_id=command.layer_id,
        expected_version=command.expected_version,
        target_state="ACTIVE",
        reason=command.reason,
        actor=command.actor,
        tripped_experiments=[],
    )


def evaluate_auto_trip_signals(
    guardrail: GuardrailEvaluation | None = None,
    srm: SRMResult | None = None,
    auto_trip_on_noshow: bool = True,
    auto_trip_on_srm: bool = True,
) -> AutoTripDecision:
    """结合爽约率护栏与 SRM 后验风险综合判定是否需要自动熔断实验层。"""
    reasons: list[str] = []
    tripped_exps: list[str] = []
    metrics: dict[str, Any] = {}

    if guardrail is not None:
        metrics["noshow_rate_delta"] = round(guardrail.noshow_rate_delta, 6)
        metrics["cuped_noshow_delta"] = round(guardrail.cuped_noshow_delta, 6)
        metrics["deal_rate_delta"] = round(guardrail.deal_rate_delta, 6)
        metrics["guardrail_z_score"] = round(guardrail.z_score, 6)
        if auto_trip_on_noshow and guardrail.should_trip:
            reasons.extend(guardrail.breach_reasons)
            tripped_exps.append(guardrail.experiment_id)

    if srm is not None:
        metrics["srm_chi_square"] = round(srm.chi_square, 6)
        metrics["srm_p_value"] = float(f"{srm.p_value:.12g}")
        metrics["srm_severe_posterior"] = round(srm.severe_posterior_risk, 8)
        if auto_trip_on_srm and srm.should_trip:
            reasons.append(
                f"srm_severe_mismatch:p={srm.p_value:.3e},posterior={srm.severe_posterior_risk:.4f}"
            )

    return AutoTripDecision(
        should_trip=len(reasons) > 0,
        reasons=tuple(reasons),
        tripped_experiments=tuple(sorted(set(tripped_exps))),
        trigger_metrics=metrics,
    )


def build_breaker_status(row: dict[str, Any], routing_digest: str) -> BreakerStatus:
    return BreakerStatus(
        layer_id=row["layer_id"],
        domain_id=row["domain_id"],
        state=row["state"],
        version=int(row["version"]),
        tripped_experiments=tuple(row.get("tripped_experiments", [])),
        routing_digest=routing_digest,
        updated_at=row["updated_at"],
        updated_by=row["updated_by"],
        reason=row["reason"],
    )
