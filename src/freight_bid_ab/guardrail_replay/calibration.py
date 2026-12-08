"""回放专用的平移不变 CUPED 校准器。

“历史赔付分整体抬高”是典型的加性/仿射偏移：校准系数
``theta = Cov(X, Y) / Var(X)`` 与 CUPED 投影项 ``theta * (X - mean(X))``
在数学上与任意平移无关。本模块在拟合前先以首个历史分值为锚点做精确/稳健
中心化，再用 Welford 递推，保证分值处于 ``1e15`` 极端量级时校准结论不漂移。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Sequence

from ..noshow_guardrail.guardrail_eval import WelfordPairedAccumulator
from .exact_ratios import NumberLike, to_exact


@dataclass(frozen=True)
class ShiftInvariantCalibration:
    """平移不变校准结果（同时保留绝对锚点与中心化统计）。"""

    theta: float
    anchor: float
    centered_mean_x: float
    absolute_mean_x: float
    variance_x: float
    covariance_xy: float
    variance_y: float
    count: int
    variance_reduction_ratio: float
    anchor_exact: str

    def adjust_covariate(self, covariate: NumberLike | float) -> float:
        """返回 ``(x - anchor) - mean(x - anchor)`` 的稳健中心化差值。"""
        if isinstance(covariate, float) and not math.isfinite(covariate):
            return 0.0
        try:
            exact_x = to_exact(covariate)  # type: ignore[arg-type]
            exact_anchor = Fraction(self.anchor_exact)
            centered = float(exact_x - exact_anchor)
        except (TypeError, ValueError):
            centered = float(covariate) - self.anchor  # type: ignore[arg-type]
        return centered - self.centered_mean_x

    def cuped_adjust(self, outcome: float, covariate: NumberLike | float) -> float:
        return outcome - self.theta * self.adjust_covariate(covariate)

    def to_dict(self) -> dict[str, object]:
        return {
            "theta": round(self.theta, 10),
            "anchor": self.anchor,
            "anchor_exact": self.anchor_exact,
            "centered_mean_x": round(self.centered_mean_x, 12),
            "absolute_mean_x": self.absolute_mean_x,
            "variance_x": round(self.variance_x, 12),
            "covariance_xy": round(self.covariance_xy, 12),
            "variance_y": round(self.variance_y, 12),
            "valid_pre_count": self.count,
            "variance_reduction_ratio": round(self.variance_reduction_ratio, 6),
            "shift_invariant": True,
        }


def fit_shift_invariant_cuped(
    history: Sequence[tuple[NumberLike, float]] | Iterable[tuple[NumberLike, float]],
    *,
    min_variance: float = 1e-15,
) -> ShiftInvariantCalibration:
    """在 ``(历史赔付分 X, 历史结果 Y)`` 配对样本上拟合平移不变 CUPED。

    锚点取首条样本的 X（保留精确分数字面量），Welford 在中心化小量级值上累积；
    因此把全部 X 加上同一常数（或整体抬高若干数量级）后，``theta`` 与纠偏值
    在浮点容差内完全一致。
    """
    records = list(history)
    paired = WelfordPairedAccumulator()
    anchor_exact: Fraction | None = None
    for x_raw, y in records:
        x_exact = to_exact(x_raw)
        if anchor_exact is None:
            anchor_exact = x_exact
        x_centered = float(x_exact - anchor_exact)
        paired.add(x_centered, float(y))

    var_x = paired.variance_x
    var_y = paired.variance_y
    cov_xy = paired.covariance

    if paired.count < 2 or var_x <= min_variance:
        theta = 0.0
        var_red = 0.0
    else:
        theta = cov_xy / var_x
        if var_y > min_variance:
            corr_sq = min(1.0, max(0.0, (cov_xy * cov_xy) / (var_x * var_y)))
            var_red = corr_sq
        else:
            var_red = 0.0

    anchor_float = float(anchor_exact) if anchor_exact is not None else 0.0
    return ShiftInvariantCalibration(
        theta=theta,
        anchor=anchor_float,
        centered_mean_x=paired.centered_mean_x,
        absolute_mean_x=anchor_float + paired.centered_mean_x,
        variance_x=var_x,
        covariance_xy=cov_xy,
        variance_y=var_y,
        count=paired.count,
        variance_reduction_ratio=var_red,
        anchor_exact=str(anchor_exact if anchor_exact is not None else Fraction(0)),
    )
