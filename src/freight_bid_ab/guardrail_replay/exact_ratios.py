"""极端分值下的精确比例判定与无损数值转换。

护栏回放的裁决路径不允许使用二进制浮点直接比较比例：当历史赔付分被整体抬高到
``1e15`` 量级、或阈值落在分数边界附近时，``n / d >= t`` 可能因舍入把真实异常
判成正常（漏判）。本模块统一使用 :class:`fractions.Fraction` / 整数交叉相乘完成
比例与阈值比较，并提供对 int / float / str / Decimal 输入的精确化转换。
"""

from __future__ import annotations

import math
from decimal import Decimal
from fractions import Fraction
from typing import Mapping

NumberLike = int | float | str | Decimal | Fraction


def to_exact(value: NumberLike) -> Fraction:
    """把任意分值/比例输入无损转换为 :class:`Fraction`。

    - ``int`` / ``Fraction`` 原样精确表示；
    - ``str`` / ``Decimal`` 按十进制字面量精确解析（``"0.085" -> 17/200``）；
    - ``float`` 取其二进制精确值（调用方若想表达十进制意图应传字符串）。
    """
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):  # bool 是 int 子类，先排除
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty numeric string")
        return Fraction(text)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite numeric value: {value!r}")
        return Fraction(value)
    raise TypeError(f"unsupported exact numeric type: {type(value)!r}")


def threshold_fraction(threshold: NumberLike) -> Fraction:
    """策略阈值统一转成精确分数；float 阈值按其十进制短表示解析。"""
    if isinstance(threshold, float):
        # 策略文件中的 0.015/0.085 等都是十进制字面量，按 repr 短串解析，
        # 避免 0.015 的二进制近似参与边界比较。
        return Fraction(repr(threshold))
    return to_exact(threshold)


class ExactRatio:
    """不可变精确比例 ``numerator / denominator``，所有比较走整数交叉相乘。"""

    __slots__ = ("numerator", "denominator", "_value")

    def __init__(self, numerator: int, denominator: int) -> None:
        numerator = int(numerator)
        denominator = int(denominator)
        if denominator == 0:
            raise ZeroDivisionError("ratio denominator must be non-zero")
        if denominator < 0:
            numerator, denominator = -numerator, -denominator
        self.numerator = numerator
        self.denominator = denominator
        self._value = Fraction(numerator, denominator)

    @classmethod
    def from_counts(cls, numerator: int, denominator: int) -> "ExactRatio":
        return cls(numerator, denominator)

    @classmethod
    def from_value(cls, value: NumberLike) -> "ExactRatio":
        exact = to_exact(value)
        return cls(exact.numerator, exact.denominator)

    @property
    def fraction(self) -> Fraction:
        return self._value

    def as_float(self) -> float:
        return float(self._value)

    def _target(self, other: "NumberLike | ExactRatio") -> Fraction:
        return other.fraction if isinstance(other, ExactRatio) else threshold_fraction(other)

    def compare(self, other: "NumberLike | ExactRatio") -> int:
        """返回 -1 / 0 / 1，表示本比例相对 ``other`` 的大小（精确交叉相乘）。"""
        target = self._target(other)
        left = self._value.numerator * target.denominator
        right = target.numerator * self._value.denominator
        if left < right:
            return -1
        if left > right:
            return 1
        return 0

    def __ge__(self, other: object) -> bool:
        return self.compare(other) >= 0  # type: ignore[arg-type]

    def __gt__(self, other: object) -> bool:
        return self.compare(other) > 0  # type: ignore[arg-type]

    def __le__(self, other: object) -> bool:
        return self.compare(other) <= 0  # type: ignore[arg-type]

    def __lt__(self, other: object) -> bool:
        return self.compare(other) < 0  # type: ignore[arg-type]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, ExactRatio):
            return self._value == other._value
        try:
            return self.compare(other) == 0  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return NotImplemented

    def __hash__(self) -> int:
        return hash(self._value)

    def __repr__(self) -> str:
        return f"ExactRatio({self.numerator}/{self.denominator}={float(self._value):.12g})"


def ratio_meets_threshold(
    numerator: int,
    denominator: int,
    threshold: NumberLike,
    *,
    inclusive: bool = True,
) -> bool:
    """精确判断 ``numerator/denominator`` 是否达到阈值（默认 ``>=``）。

    完全使用整数交叉相乘：``num * t_den ? t_num * den``，不经过任何 float 除法。
    分母非正（无样本）时安全返回 ``False``。
    """
    if denominator <= 0:
        return False
    target = threshold_fraction(threshold)
    left = int(numerator) * target.denominator
    right = target.numerator * int(denominator)
    return left >= right if inclusive else left > right


def ratio_delta_exceeds(
    num_a: int,
    den_a: int,
    num_b: int,
    den_b: int,
    max_delta: NumberLike,
    *,
    direction: str = "above",
) -> bool:
    """精确判断两比例之差是否超过 ``max_delta``。

    ``direction="above"`` 判定 ``a - b >= max_delta``（爽约率飙升）；
    ``direction="below"`` 判定 ``b - a >= |max_delta|``（成交率下滑等）。
    无样本臂按比例 0 处理。
    """
    delta = threshold_fraction(max_delta)
    if delta < 0:
        delta = -delta
    a = Fraction(int(num_a), int(den_a)) if den_a > 0 else Fraction(0)
    b = Fraction(int(num_b), int(den_b)) if den_b > 0 else Fraction(0)
    diff = a - b if direction == "above" else b - a
    return diff >= delta


class ExactWeightedRatioAccumulator:
    """按分值加权的精确比例累积器（如极端赔付分加权爽约比例）。

    每个样本贡献 ``weight * positive`` 到分子、``weight`` 到分母，权重可以是
    极端量级的 int / 十进制字符串 / Decimal；全部以 :class:`Fraction` 精确求和，
    避免 ``sum(w*x)/sum(w)`` 在 ``1e15`` 量级上因浮点 ULP 丢失样本差异。
    状态仅保留两个分数（O(1) 内存），可流式喂入十万条记录。
    """

    __slots__ = ("_numerator", "_denominator", "count")

    def __init__(self) -> None:
        self._numerator: Fraction = Fraction(0)
        self._denominator: Fraction = Fraction(0)
        self.count: int = 0

    def add(self, weight: NumberLike, positive: int | bool = 0) -> None:
        w = to_exact(weight)
        self.count += 1
        if w <= 0:
            # 非正权重不参与比例（与护栏对非法计数的兜底一致）
            return
        p = 1 if int(positive) > 0 else 0
        self._numerator += w * p
        self._denominator += w

    @property
    def ratio(self) -> Fraction:
        return self._numerator / self._denominator if self._denominator > 0 else Fraction(0)

    def ratio_float(self) -> float:
        return float(self.ratio)

    def breaches(self, threshold: NumberLike, *, inclusive: bool = True) -> bool:
        target = threshold_fraction(threshold)
        if self._denominator <= 0:
            return False
        return self.ratio >= target if inclusive else self.ratio > target

    def as_dict(self) -> dict[str, object]:
        return {
            "count": self.count,
            "weighted_numerator": f"{self._numerator.numerator}/{self._numerator.denominator}",
            "weighted_denominator": f"{self._denominator.numerator}/{self._denominator.denominator}",
            "ratio_exact": f"{self.ratio.numerator}/{self.ratio.denominator}",
            "ratio": float(self.ratio),
        }


def exact_sample_ratio_anomaly(
    observed: Mapping[str, int],
    expected_weights: Mapping[str, NumberLike],
    *,
    max_relative_drift: NumberLike = "0.10",
    min_total: int = 1,
) -> dict[str, object]:
    """样本比例异常的精确判定（SRM 比例一致性的无浮点兜底）。

    以各臂期望权重的精确分数为基准，计算观测占比与期望占比的相对漂移；
    任一臂漂移严格超过 ``max_relative_drift`` 即返回异常。全部比较走交叉相乘，
    极端计数/分值下不会因精度损失漏判。
    """
    arms = sorted(expected_weights.keys())
    weights = {arm: threshold_fraction(expected_weights[arm]) for arm in arms}
    weight_sum = sum(weights.values(), Fraction(0))
    if weight_sum <= 0:
        raise ValueError("expected_weights must be positive")
    counts = {arm: max(0, int(observed.get(arm, 0))) for arm in arms}
    total = sum(counts.values())
    limit = threshold_fraction(max_relative_drift)

    details: list[dict[str, object]] = []
    anomalous = False
    if total < min_total:
        return {"is_anomaly": False, "reason": "INSUFFICIENT_SAMPLE", "total": total, "arms": details}

    for arm in arms:
        expected_share = weights[arm] / weight_sum
        observed_share = Fraction(counts[arm], total)
        diff = observed_share - expected_share
        if diff < 0:
            diff = -diff
        # diff / expected_share > limit  <=>  diff.num * exp.den * limit.den
        #                                         > limit.num * exp.num * diff.den
        breached = (
            diff.numerator * expected_share.denominator * limit.denominator
            > limit.numerator * expected_share.numerator * diff.denominator
        )
        anomalous = anomalous or breached
        details.append(
            {
                "arm": arm,
                "observed_count": counts[arm],
                "observed_share_exact": f"{observed_share.numerator}/{observed_share.denominator}",
                "expected_share_exact": f"{expected_share.numerator}/{expected_share.denominator}",
                "relative_drift": float(diff / expected_share) if expected_share > 0 else 0.0,
                "breached": breached,
            }
        )
    return {
        "is_anomaly": anomalous,
        "reason": "RATIO_MISMATCH" if anomalous else "OK",
        "total": total,
        "max_relative_drift": float(limit),
        "arms": details,
    }
