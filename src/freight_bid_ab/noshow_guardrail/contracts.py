"""爽约率护栏、CUPED 协变量与 Welford 稳健统计公开数据契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.ab_wal_store import FreightABError


class TemporalLeakageError(FreightABError):
    """实验后样本混入 CUPED 前置协变量拟合窗口时抛出的时间穿越异常。"""

    def __init__(self, experiment_start_ts: int, offending_records: list[dict[str, Any]]) -> None:
        super().__init__(
            message=(
                f"Detected {len(offending_records)} covariate record(s) at or after "
                f"experiment_start_ts={experiment_start_ts}"
            ),
            error_code="ERR_TEMPORAL_LEAKAGE",
            status_code=422,
            details={
                "experiment_start_ts": experiment_start_ts,
                "offending_records": offending_records[:5],
            },
        )


@dataclass(frozen=True)
class PrePeriodRecord:
    """实验前历史周期协变量与历史结果配对记录。"""

    driver_id: str
    recorded_ts: int
    pre_noshow_rate: float
    pre_outcome: float
    phase: str = "pre"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PrePeriodRecord:
        return cls(
            driver_id=str(data["driver_id"]),
            recorded_ts=int(data["recorded_ts"]),
            pre_noshow_rate=float(data["pre_noshow_rate"]),
            pre_outcome=float(data["pre_outcome"]),
            phase=str(data.get("phase", "pre")),
        )


@dataclass(frozen=True)
class ExposureOutcome:
    """实验期内单条曝光/接单/放空爽约观测样本。"""

    driver_id: str
    exposed: int
    accepted: int
    noshow: int
    quote_price: float
    pre_covariate: float = 0.0
    recorded_ts: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExposureOutcome:
        return cls(
            driver_id=str(data["driver_id"]),
            exposed=int(data.get("exposed", 1)),
            accepted=int(data.get("accepted", 0)),
            noshow=int(data.get("noshow", 0)),
            quote_price=float(data.get("quote_price", 0.0)),
            pre_covariate=float(data.get("pre_covariate", 0.0)),
            recorded_ts=int(data.get("recorded_ts", 0)),
        )


@dataclass(frozen=True)
class WelfordStats:
    """Welford 在线稳健统计摘要。"""

    count: int
    mean: float
    variance: float
    std: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": round(self.mean, 8),
            "variance": round(self.variance, 10),
            "std": round(self.std, 8),
        }


@dataclass(frozen=True)
class CupedEstimate:
    """仅基于实验前历史窗口拟合得到的 CUPED 投影参数。"""

    theta: float
    pre_covariate_mean: float
    pre_covariate_variance: float
    pre_covariance: float
    valid_pre_count: int
    excluded_leaked_count: int
    variance_reduction_ratio: float
    covariate_anchor: float = 0.0
    pre_covariate_centered_mean: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "theta": round(self.theta, 8),
            "pre_covariate_mean": round(self.pre_covariate_mean, 8),
            "pre_covariate_variance": round(self.pre_covariate_variance, 10),
            "pre_covariance": round(self.pre_covariance, 10),
            "valid_pre_count": self.valid_pre_count,
            "excluded_leaked_count": self.excluded_leaked_count,
            "variance_reduction_ratio": round(self.variance_reduction_ratio, 6),
            "covariate_anchor": self.covariate_anchor,
            "pre_covariate_centered_mean": round(self.pre_covariate_centered_mean, 10),
        }


@dataclass(frozen=True)
class ArmMetrics:
    """单个实验臂的曝光、成交、爽约率与 CUPED 纠偏统计。"""

    arm_name: str
    exposures: int
    deals: int
    noshows: int
    deal_rate: float
    noshow_rate: float
    noshow_per_exposure: float
    raw_outcome_stats: WelfordStats
    cuped_outcome_stats: WelfordStats
    quote_price_stats: WelfordStats
    sample_status: str
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_name": self.arm_name,
            "exposures": self.exposures,
            "deals": self.deals,
            "noshows": self.noshows,
            "deal_rate": round(self.deal_rate, 6),
            "noshow_rate": round(self.noshow_rate, 6),
            "noshow_per_exposure": round(self.noshow_per_exposure, 6),
            "raw_outcome_stats": self.raw_outcome_stats.to_dict(),
            "cuped_outcome_stats": self.cuped_outcome_stats.to_dict(),
            "quote_price_stats": self.quote_price_stats.to_dict(),
            "sample_status": self.sample_status,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class GuardrailPolicy:
    """放空爽约率与成交率护栏策略参数。"""

    max_noshow_rate_delta: float = 0.015
    max_noshow_rate_absolute: float = 0.085
    min_deal_rate_delta: float = -0.02
    z_threshold: float = 1.96
    min_arm_exposures: int = 20
    cuped_enabled: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GuardrailPolicy:
        return cls(
            max_noshow_rate_delta=float(data.get("max_noshow_rate_delta", 0.015)),
            max_noshow_rate_absolute=float(data.get("max_noshow_rate_absolute", 0.085)),
            min_deal_rate_delta=float(data.get("min_deal_rate_delta", -0.02)),
            z_threshold=float(data.get("z_threshold", 1.96)),
            min_arm_exposures=int(data.get("min_arm_exposures", 20)),
            cuped_enabled=bool(data.get("cuped_enabled", True)),
        )


@dataclass(frozen=True)
class GuardrailEvaluation:
    """护栏对比评估输出。"""

    layer_id: str
    experiment_id: str
    control: ArmMetrics
    treatment: ArmMetrics
    cuped: CupedEstimate
    noshow_rate_delta: float
    cuped_noshow_delta: float
    deal_rate_delta: float
    z_score: float
    should_trip: bool
    severity: str
    breach_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "control": self.control.to_dict(),
            "treatment": self.treatment.to_dict(),
            "cuped": self.cuped.to_dict(),
            "noshow_rate_delta": round(self.noshow_rate_delta, 6),
            "cuped_noshow_delta": round(self.cuped_noshow_delta, 6),
            "deal_rate_delta": round(self.deal_rate_delta, 6),
            "z_score": round(self.z_score, 6),
            "should_trip": self.should_trip,
            "severity": self.severity,
            "breach_reasons": list(self.breach_reasons),
        }
