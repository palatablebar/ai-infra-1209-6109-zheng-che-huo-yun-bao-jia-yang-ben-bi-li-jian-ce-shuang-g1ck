"""SRM 卡方检验与后验风险评分公开数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.ab_wal_store import FreightABError


@dataclass(frozen=True)
class SRMPolicy:
    """SRM 显著性与后验风险判定策略。"""

    alpha: float = 0.001
    min_total_samples: int = 50
    severe_posterior_threshold: float = 0.90
    prior_balanced: float = 0.70
    prior_mild_drift: float = 0.20
    prior_severe_mismatch: float = 0.10

    def __post_init__(self) -> None:
        if not (0.0 < self.alpha < 1.0):
            raise FreightABError(f"SRM alpha must be in (0, 1), got {self.alpha}")
        if self.min_total_samples < 1:
            raise FreightABError("min_total_samples must be >= 1")
        if self.prior_balanced <= 0 or self.prior_mild_drift <= 0 or self.prior_severe_mismatch <= 0:
            raise FreightABError("All SRM hypothesis priors must be strictly positive")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SRMPolicy:
        priors = data.get("hypothesis_priors") or {}
        return cls(
            alpha=float(data.get("alpha", 0.001)),
            min_total_samples=int(data.get("min_total_samples", 50)),
            severe_posterior_threshold=float(data.get("severe_posterior_threshold", 0.90)),
            prior_balanced=float(priors.get("balanced", 0.70)),
            prior_mild_drift=float(priors.get("mild_drift", 0.20)),
            prior_severe_mismatch=float(priors.get("severe_mismatch", 0.10)),
        )

    def priors_map(self) -> dict[str, float]:
        return {
            "balanced": self.prior_balanced,
            "mild_drift": self.prior_mild_drift,
            "severe_mismatch": self.prior_severe_mismatch,
        }


@dataclass(frozen=True)
class SRMCheckRequest:
    """单个实验层的分流比例一致性检验请求。"""

    layer_id: str
    expected_ratios: dict[str, float]
    observed_counts: dict[str, int]
    override_log_likelihoods: dict[str, float] | None = None

    def __post_init__(self) -> None:
        if not self.layer_id or not self.layer_id.strip():
            raise FreightABError("layer_id must be non-empty for SRM check")
        if len(self.expected_ratios) < 2:
            raise FreightABError("SRM check requires at least 2 experiment arms")


@dataclass(frozen=True)
class ArmSRMDetail:
    """单个实验臂的期望与实测分流明细。"""

    experiment_id: str
    expected_share: float
    observed_share: float
    expected_count: float
    observed_count: int
    chi_contribution: float
    relative_drift: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "expected_share": round(self.expected_share, 6),
            "observed_share": round(self.observed_share, 6),
            "expected_count": round(self.expected_count, 4),
            "observed_count": self.observed_count,
            "chi_contribution": round(self.chi_contribution, 6),
            "relative_drift": round(self.relative_drift, 6),
        }


@dataclass(frozen=True)
class SRMResult:
    """SRM 卡方检验与稳定后验风险评分结果。"""

    layer_id: str
    total_observed: int
    degrees_of_freedom: int
    chi_square: float
    p_value: float
    alpha: float
    is_srm: bool
    should_trip: bool
    risk_level: str
    severe_posterior_risk: float
    posterior_by_hypothesis: dict[str, float]
    log_likelihoods: dict[str, float]
    arm_details: tuple[ArmSRMDetail, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "total_observed": self.total_observed,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi_square": round(self.chi_square, 6),
            "p_value": float(f"{self.p_value:.12g}"),
            "alpha": self.alpha,
            "is_srm": self.is_srm,
            "should_trip": self.should_trip,
            "risk_level": self.risk_level,
            "severe_posterior_risk": round(self.severe_posterior_risk, 8),
            "posterior_by_hypothesis": {
                k: round(v, 8) for k, v in self.posterior_by_hypothesis.items()
            },
            "log_likelihoods": {
                k: round(v, 6) for k, v in self.log_likelihoods.items()
            },
            "arm_details": [item.to_dict() for item in self.arm_details],
        }
