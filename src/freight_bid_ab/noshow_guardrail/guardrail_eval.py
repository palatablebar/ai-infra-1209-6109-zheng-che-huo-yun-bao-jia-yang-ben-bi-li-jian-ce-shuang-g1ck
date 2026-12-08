"""Welford 稳健方差、前测无泄露 CUPED 纠偏与空正样本安全护栏评估实现。"""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from .contracts import (
    ArmMetrics,
    CupedEstimate,
    ExposureOutcome,
    GuardrailEvaluation,
    GuardrailPolicy,
    PrePeriodRecord,
    TemporalLeakageError,
    WelfordStats,
)


class WelfordAccumulator:
    """单变量 Welford 在线均值与样本方差累积器，避免大偏移量灾难性相消。

    内部以首个观测值为锚点做平移中心化：即使指标整体抬高到 ``1e15`` 量级、
    相邻差异远小于浮点 ULP，也能在小量级的中心化值上完成递推，保证均值/方差
    与平移前严格一致（均值对外仍还原为绝对量级）。
    """

    def __init__(self, anchor: float | None = None) -> None:
        self.count: int = 0
        self.mean: float = 0.0
        self._m2: float = 0.0
        self._anchor: float | None = float(anchor) if anchor is not None else None

    @property
    def anchor(self) -> float:
        return self._anchor if self._anchor is not None else 0.0

    def add(self, value: float) -> None:
        if not math.isfinite(value):
            return
        if self.count == 0:
            if self._anchor is None:
                self._anchor = float(value)
            centered = float(value) - self._anchor
        else:
            centered = float(value) - (self._anchor or 0.0)
        self.count += 1
        delta = centered - self.mean
        self.mean += delta / self.count
        delta2 = centered - self.mean
        self._m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for val in values:
            self.add(val)

    def summarize(self) -> WelfordStats:
        if self.count == 0:
            return WelfordStats(count=0, mean=0.0, variance=0.0, std=0.0)
        absolute_mean = (self._anchor or 0.0) + self.mean
        if self.count == 1:
            return WelfordStats(count=1, mean=absolute_mean, variance=0.0, std=0.0)
        variance = max(0.0, self._m2 / (self.count - 1))
        return WelfordStats(
            count=self.count,
            mean=absolute_mean,
            variance=variance,
            std=math.sqrt(variance),
        )


class WelfordPairedAccumulator:
    """双变量 Welford 在线协方差与方差累积器，用于高数值精度 CUPED 拟合。

    X/Y 分别以首个观测为锚点平移中心化后再递推，对“历史赔付分整体抬高”
    一类极端加性偏移保持校准系数稳定。
    """

    def __init__(self) -> None:
        self.count: int = 0
        self.mean_x: float = 0.0
        self.mean_y: float = 0.0
        self._m2_x: float = 0.0
        self._m2_y: float = 0.0
        self._co_moment: float = 0.0
        self._anchor_x: float | None = None
        self._anchor_y: float | None = None

    @property
    def anchor_x(self) -> float:
        return self._anchor_x if self._anchor_x is not None else 0.0

    @property
    def anchor_y(self) -> float:
        return self._anchor_y if self._anchor_y is not None else 0.0

    @property
    def centered_mean_x(self) -> float:
        return self.mean_x

    @property
    def centered_mean_y(self) -> float:
        return self.mean_y

    def add(self, x: float, y: float) -> None:
        if not (math.isfinite(x) and math.isfinite(y)):
            return
        if self.count == 0:
            self._anchor_x = float(x)
            self._anchor_y = float(y)
            cx = 0.0
            cy = 0.0
        else:
            cx = float(x) - (self._anchor_x or 0.0)
            cy = float(y) - (self._anchor_y or 0.0)
        self.count += 1
        dx = cx - self.mean_x
        dy = cy - self.mean_y
        self.mean_x += dx / self.count
        self.mean_y += dy / self.count
        dx2 = cx - self.mean_x
        dy2 = cy - self.mean_y
        self._m2_x += dx * dx2
        self._m2_y += dy * dy2
        self._co_moment += dx * dy2

    @property
    def variance_x(self) -> float:
        return max(0.0, self._m2_x / (self.count - 1)) if self.count >= 2 else 0.0

    @property
    def variance_y(self) -> float:
        return max(0.0, self._m2_y / (self.count - 1)) if self.count >= 2 else 0.0

    @property
    def covariance(self) -> float:
        return (self._co_moment / (self.count - 1)) if self.count >= 2 else 0.0

    def absolute_mean_x(self) -> float:
        return (self._anchor_x or 0.0) + self.mean_x if self.count else 0.0

    def absolute_mean_y(self) -> float:
        return (self._anchor_y or 0.0) + self.mean_y if self.count else 0.0


def fit_pre_experiment_cuped(
    pre_history: Sequence[PrePeriodRecord],
    experiment_start_ts: int,
    strict_temporal_guard: bool = True,
) -> CupedEstimate:
    """严格限定在实验开始前的历史样本上拟合 CUPED 系数 theta，禁止实验后数据泄露。"""
    offending: list[dict[str, object]] = []
    valid_records: list[PrePeriodRecord] = []

    for rec in pre_history:
        if rec.recorded_ts >= experiment_start_ts or rec.phase != "pre":
            offending.append(
                {
                    "driver_id": rec.driver_id,
                    "recorded_ts": rec.recorded_ts,
                    "phase": rec.phase,
                }
            )
            continue
        valid_records.append(rec)

    if offending and strict_temporal_guard:
        raise TemporalLeakageError(
            experiment_start_ts=experiment_start_ts,
            offending_records=offending,
        )

    paired = WelfordPairedAccumulator()
    for rec in valid_records:
        paired.add(rec.pre_noshow_rate, rec.pre_outcome)

    var_x = paired.variance_x
    var_y = paired.variance_y
    cov_xy = paired.covariance

    if paired.count < 2 or var_x <= 1e-15:
        theta = 0.0
        var_red = 0.0
    else:
        theta = cov_xy / var_x
        if var_y > 1e-15:
            corr_sq = min(1.0, max(0.0, (cov_xy * cov_xy) / (var_x * var_y)))
            var_red = corr_sq
        else:
            var_red = 0.0

    return CupedEstimate(
        theta=theta,
        pre_covariate_mean=paired.absolute_mean_x(),
        pre_covariate_variance=var_x,
        pre_covariance=cov_xy,
        valid_pre_count=paired.count,
        excluded_leaked_count=len(offending),
        variance_reduction_ratio=var_red,
        covariate_anchor=paired.anchor_x,
        pre_covariate_centered_mean=paired.centered_mean_x,
    )


def summarize_arm_metrics(
    arm_name: str,
    samples: Sequence[ExposureOutcome],
    cuped: CupedEstimate,
    min_arm_exposures: int = 20,
    cuped_enabled: bool = True,
) -> ArmMetrics:
    """计算单个实验臂指标；对零曝光、零接单或零爽约样本进行安全兜底而不除零崩溃。"""
    exposures = 0
    deals = 0
    noshows = 0
    raw_acc = WelfordAccumulator()
    cuped_acc = WelfordAccumulator()
    price_acc = WelfordAccumulator()

    theta = cuped.theta if cuped_enabled else 0.0

    for sample in samples:
        exp_cnt = max(0, int(sample.exposed))
        acc_cnt = max(0, min(exp_cnt, int(sample.accepted))) if exp_cnt > 0 else 0
        ns_cnt = max(0, min(acc_cnt, int(sample.noshow))) if acc_cnt > 0 else 0

        exposures += exp_cnt
        deals += acc_cnt
        noshows += ns_cnt

        if exp_cnt > 0:
            outcome = (ns_cnt / acc_cnt) if acc_cnt > 0 else 0.0
            if cuped_enabled and cuped.valid_pre_count > 0:
                # 锚点中心化差值：在极端整体抬高的赔付分上仍保留小尺度协变量差异，
                # 等价于 sample.pre_covariate - pre_covariate_mean，但避免大偏移相消。
                cov_diff = (
                    float(sample.pre_covariate) - cuped.covariate_anchor
                ) - cuped.pre_covariate_centered_mean
            else:
                cov_diff = float(sample.pre_covariate) - cuped.pre_covariate_mean
            adjusted = outcome - theta * cov_diff
            raw_acc.add(outcome)
            cuped_acc.add(adjusted)
            if sample.quote_price > 0.0:
                price_acc.add(sample.quote_price)

    warnings: list[str] = []
    deal_rate = (deals / exposures) if exposures > 0 else 0.0
    noshow_rate = (noshows / deals) if deals > 0 else 0.0
    noshow_per_exposure = (noshows / exposures) if exposures > 0 else 0.0

    if exposures == 0:
        sample_status = "EMPTY_ARM"
        warnings.append("zero_exposures")
    elif deals == 0:
        sample_status = "ZERO_POSITIVE"
        warnings.append("zero_accepted_deals")
    elif noshows == 0:
        sample_status = "ZERO_NOSHOW"
        warnings.append("zero_noshow_positives")
    elif exposures < min_arm_exposures:
        sample_status = "INSUFFICIENT_SAMPLE"
        warnings.append(f"exposures_below_min:{min_arm_exposures}")
    else:
        sample_status = "OK"

    return ArmMetrics(
        arm_name=arm_name,
        exposures=exposures,
        deals=deals,
        noshows=noshows,
        deal_rate=deal_rate,
        noshow_rate=noshow_rate,
        noshow_per_exposure=noshow_per_exposure,
        raw_outcome_stats=raw_acc.summarize(),
        cuped_outcome_stats=cuped_acc.summarize(),
        quote_price_stats=price_acc.summarize(),
        sample_status=sample_status,
        warnings=tuple(warnings),
    )


def evaluate_guardrail_pair(
    layer_id: str,
    experiment_id: str,
    experiment_start_ts: int,
    pre_history: Sequence[PrePeriodRecord],
    control_samples: Sequence[ExposureOutcome],
    treatment_samples: Sequence[ExposureOutcome],
    policy: GuardrailPolicy,
    strict_temporal_guard: bool = True,
) -> GuardrailEvaluation:
    """运行放空爽约率、报价成交率及前测 CUPED 护栏对比评估。"""
    cuped = fit_pre_experiment_cuped(
        pre_history=pre_history,
        experiment_start_ts=experiment_start_ts,
        strict_temporal_guard=strict_temporal_guard,
    )
    control = summarize_arm_metrics(
        arm_name="control",
        samples=control_samples,
        cuped=cuped,
        min_arm_exposures=policy.min_arm_exposures,
        cuped_enabled=policy.cuped_enabled,
    )
    treatment = summarize_arm_metrics(
        arm_name="treatment",
        samples=treatment_samples,
        cuped=cuped,
        min_arm_exposures=policy.min_arm_exposures,
        cuped_enabled=policy.cuped_enabled,
    )

    noshow_rate_delta = treatment.noshow_rate - control.noshow_rate
    cuped_delta = treatment.cuped_outcome_stats.mean - control.cuped_outcome_stats.mean
    deal_rate_delta = treatment.deal_rate - control.deal_rate

    se_sq = 0.0
    if control.cuped_outcome_stats.count > 0:
        se_sq += control.cuped_outcome_stats.variance / control.cuped_outcome_stats.count
    if treatment.cuped_outcome_stats.count > 0:
        se_sq += treatment.cuped_outcome_stats.variance / treatment.cuped_outcome_stats.count
    se = math.sqrt(se_sq) if se_sq > 0.0 else 0.0
    z_score = (cuped_delta / se) if se > 1e-12 else 0.0

    breaches: list[str] = []
    sufficient = (
        control.exposures >= policy.min_arm_exposures
        and treatment.exposures >= policy.min_arm_exposures
        and treatment.deals > 0
    )

    if sufficient:
        if noshow_rate_delta >= policy.max_noshow_rate_delta and (
            z_score >= policy.z_threshold or noshow_rate_delta >= policy.max_noshow_rate_delta * 1.5
        ):
            breaches.append(
                f"noshow_rate_spike:delta={noshow_rate_delta:.4f}>={policy.max_noshow_rate_delta:.4f}"
            )
        if treatment.noshow_rate >= policy.max_noshow_rate_absolute:
            breaches.append(
                f"noshow_rate_absolute_breach:{treatment.noshow_rate:.4f}>={policy.max_noshow_rate_absolute:.4f}"
            )
        if deal_rate_delta <= policy.min_deal_rate_delta:
            breaches.append(
                f"deal_rate_drop:delta={deal_rate_delta:.4f}<={policy.min_deal_rate_delta:.4f}"
            )

    should_trip = len(breaches) > 0
    if should_trip:
        severity = "CRITICAL"
    elif not sufficient:
        severity = "INSUFFICIENT_DATA"
    else:
        severity = "HEALTHY"

    return GuardrailEvaluation(
        layer_id=layer_id,
        experiment_id=experiment_id,
        control=control,
        treatment=treatment,
        cuped=cuped,
        noshow_rate_delta=noshow_rate_delta,
        cuped_noshow_delta=cuped_delta,
        deal_rate_delta=deal_rate_delta,
        z_score=z_score,
        should_trip=should_trip,
        severity=severity,
        breach_reasons=tuple(breaches),
    )
