"""SRM 皮尔逊卡方拟合优度检验与数值稳定 LogSumExp 后验风险评分实现。"""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from ..core.ab_wal_store import FreightABError
from .contracts import ArmSRMDetail, SRMCheckRequest, SRMPolicy, SRMResult


def stable_logsumexp(values: Sequence[float]) -> float:
    """最大值平移 LogSumExp，在 ±500 以上极端对数似然比输入下杜绝溢出与 NaN。"""
    if not values:
        raise ValueError("stable_logsumexp requires at least one value")
    finite_vals = [float(v) for v in values if not math.isnan(v)]
    if not finite_vals:
        raise ValueError("stable_logsumexp received only NaN values")
    max_val = max(finite_vals)
    if math.isinf(max_val):
        return max_val
    shifted_sum = sum(math.exp(v - max_val) for v in finite_vals)
    return max_val + math.log(shifted_sum)


def stable_softmax(log_weights: Sequence[float]) -> list[float]:
    """最大值平移 Softmax，保证输出概率严格有限且归一化和为 1。"""
    if not log_weights:
        raise ValueError("stable_softmax requires at least one weight")
    lse = stable_logsumexp(log_weights)
    probs = [math.exp(float(v) - lse) for v in log_weights]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        uniform = 1.0 / len(log_weights)
        return [uniform for _ in log_weights]
    return [p / total for p in probs]


def _gamma_p_series(a: float, x: float) -> float:
    """正则化下不完全伽马函数 P(a, x) 的幂级数展开，适用于 x < a + 1。"""
    if x <= 0.0:
        return 0.0
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(300):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) < abs(total) * 1e-13:
            break
    log_prefactor = -x + a * math.log(x) - math.lgamma(a)
    if log_prefactor < -700.0:
        return 0.0
    return min(1.0, max(0.0, total * math.exp(log_prefactor)))


def _gamma_q_continued_fraction(a: float, x: float) -> float:
    """正则化上不完全伽马函数 Q(a, x) 的修正 Lentz 连分式实现，适用于 x >= a + 1。"""
    fpmin = 1e-300
    b = x + 1.0 - a
    c = 1.0 / fpmin
    d = 1.0 / b
    h = d
    for i in range(1, 300):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < fpmin:
            d = fpmin
        c = b + an / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-13:
            break
    log_prefactor = -x + a * math.log(x) - math.lgamma(a)
    if log_prefactor < -700.0:
        return 0.0
    return min(1.0, max(0.0, math.exp(log_prefactor) * h))


def chi_square_survival(chi_sq: float, dof: int) -> float:
    """纯标准库计算卡方分布上尾概率 p = P(X >= chi_sq)。"""
    if dof < 1:
        raise ValueError("Degrees of freedom must be >= 1")
    if chi_sq <= 0.0:
        return 1.0
    if not math.isfinite(chi_sq):
        return 0.0
    if dof == 1:
        return math.erfc(math.sqrt(chi_sq / 2.0))
    if dof == 2:
        return math.exp(-chi_sq / 2.0) if chi_sq < 1400.0 else 0.0

    a = dof / 2.0
    x = chi_sq / 2.0
    if x < a + 1.0:
        return min(1.0, max(0.0, 1.0 - _gamma_p_series(a, x)))
    return _gamma_q_continued_fraction(a, x)


def compute_posterior_risk(
    log_likelihoods: Mapping[str, float],
    priors: Mapping[str, float],
) -> dict[str, float]:
    """结合先验与对数似然比，通过稳定 Softmax 计算各假设的后验概率。"""
    keys = sorted(log_likelihoods.keys())
    if not keys:
        raise FreightABError("log_likelihoods cannot be empty")
    raw_logs: list[float] = []
    for key in keys:
        prior = float(priors.get(key, 1.0 / len(keys)))
        if prior <= 0.0:
            raise FreightABError(f"Prior for hypothesis '{key}' must be > 0")
        ll = float(log_likelihoods[key])
        if math.isnan(ll):
            raise FreightABError(f"NaN log-likelihood for hypothesis '{key}'")
        raw_logs.append(math.log(prior) + ll)
    probs = stable_softmax(raw_logs)
    return {key: probs[idx] for idx, key in enumerate(keys)}


def _multinomial_log_likelihood_ratio(
    observed: list[int],
    expected_probs: list[float],
    candidate_probs: list[float],
) -> float:
    """计算相对均衡零假设的稳定对数似然比 sum(n_i * log(q_i / p_i))。"""
    llr = 0.0
    for count, p_exp, q_cand in zip(observed, expected_probs, candidate_probs):
        if count <= 0:
            continue
        p_safe = max(1e-12, p_exp)
        q_safe = max(1e-12, q_cand)
        llr += count * (math.log(q_safe) - math.log(p_safe))
    return llr


def run_srm_detection(request: SRMCheckRequest, policy: SRMPolicy) -> SRMResult:
    """执行完整 SRM 卡方检验及三假设贝叶斯后验失配风险评分。"""
    arm_ids = sorted(request.expected_ratios.keys())
    raw_weights = [float(request.expected_ratios[arm]) for arm in arm_ids]
    if any(w <= 0.0 or not math.isfinite(w) for w in raw_weights):
        raise FreightABError("All expected_ratios must be finite positive numbers")
    weight_sum = sum(raw_weights)
    expected_shares = [w / weight_sum for w in raw_weights]

    observed_list: list[int] = []
    for arm in arm_ids:
        cnt = int(request.observed_counts.get(arm, 0))
        if cnt < 0:
            raise FreightABError(f"Negative observed count for arm '{arm}': {cnt}")
        observed_list.append(cnt)

    total_observed = sum(observed_list)
    dof = len(arm_ids) - 1
    priors = policy.priors_map()

    if total_observed == 0:
        details = tuple(
            ArmSRMDetail(
                experiment_id=arm,
                expected_share=share,
                observed_share=0.0,
                expected_count=0.0,
                observed_count=0,
                chi_contribution=0.0,
                relative_drift=0.0,
            )
            for arm, share in zip(arm_ids, expected_shares)
        )
        ll_map = dict(request.override_log_likelihoods) if request.override_log_likelihoods else {
            "balanced": 0.0,
            "mild_drift": -1.0,
            "severe_mismatch": -2.0,
        }
        posterior = compute_posterior_risk(ll_map, priors)
        return SRMResult(
            layer_id=request.layer_id,
            total_observed=0,
            degrees_of_freedom=dof,
            chi_square=0.0,
            p_value=1.0,
            alpha=policy.alpha,
            is_srm=False,
            should_trip=False,
            risk_level="INSUFFICIENT_SAMPLE",
            severe_posterior_risk=posterior.get("severe_mismatch", 0.0),
            posterior_by_hypothesis=posterior,
            log_likelihoods=ll_map,
            arm_details=details,
        )

    chi_square = 0.0
    details_list: list[ArmSRMDetail] = []
    observed_shares: list[float] = []
    for arm, exp_share, obs in zip(arm_ids, expected_shares, observed_list):
        exp_cnt = total_observed * exp_share
        obs_share = obs / total_observed
        observed_shares.append(obs_share)
        contrib = ((obs - exp_cnt) ** 2) / exp_cnt if exp_cnt > 0.0 else 0.0
        chi_square += contrib
        rel_drift = (obs_share - exp_share) / exp_share if exp_share > 0.0 else 0.0
        details_list.append(
            ArmSRMDetail(
                experiment_id=arm,
                expected_share=exp_share,
                observed_share=obs_share,
                expected_count=exp_cnt,
                observed_count=obs,
                chi_contribution=contrib,
                relative_drift=rel_drift,
            )
        )

    p_value = chi_square_survival(chi_square, dof)

    if request.override_log_likelihoods:
        ll_map = {k: float(v) for k, v in request.override_log_likelihoods.items()}
    else:
        mild_probs = [
            0.75 * exp_s + 0.25 * obs_s
            for exp_s, obs_s in zip(expected_shares, observed_shares)
        ]
        bic_penalty = 0.5 * dof * math.log(max(2, total_observed))
        ll_balanced = 0.0
        ll_mild = (
            _multinomial_log_likelihood_ratio(observed_list, expected_shares, mild_probs)
            - 0.5 * bic_penalty
        )
        ll_severe = (
            _multinomial_log_likelihood_ratio(observed_list, expected_shares, observed_shares)
            - bic_penalty
        )
        ll_map = {
            "balanced": ll_balanced,
            "mild_drift": ll_mild,
            "severe_mismatch": ll_severe,
        }

    posterior = compute_posterior_risk(ll_map, priors)
    severe_risk = posterior.get("severe_mismatch", 0.0)

    if total_observed < policy.min_total_samples:
        is_srm = False
        should_trip = False
        risk_level = "INSUFFICIENT_SAMPLE"
    else:
        is_srm = p_value < policy.alpha
        should_trip = is_srm and severe_risk >= policy.severe_posterior_threshold
        if should_trip:
            risk_level = "SEVERE_SRM"
        elif is_srm or severe_risk >= 0.50:
            risk_level = "MILD_WARNING"
        else:
            risk_level = "HEALTHY"

    return SRMResult(
        layer_id=request.layer_id,
        total_observed=total_observed,
        degrees_of_freedom=dof,
        chi_square=chi_square,
        p_value=p_value,
        alpha=policy.alpha,
        is_srm=is_srm,
        should_trip=should_trip,
        risk_level=risk_level,
        severe_posterior_risk=severe_risk,
        posterior_by_hypothesis=posterior,
        log_likelihoods=ll_map,
        arm_details=tuple(details_list),
    )
