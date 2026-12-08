"""SRM 分流失配检测公开服务门面。"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .contracts import SRMCheckRequest, SRMPolicy, SRMResult
from .srm_detector import (
    chi_square_survival,
    compute_posterior_risk,
    run_srm_detection,
    stable_logsumexp,
    stable_softmax,
)


class SRMChiDetectorService:
    """对外提供皮尔逊卡方 SRM 检验与稳定 LogSumExp 后验风险评分。"""

    def __init__(self, policy: SRMPolicy | None = None) -> None:
        self.policy = policy or SRMPolicy()

    def logsumexp(self, values: Sequence[float]) -> float:
        return stable_logsumexp(values)

    def softmax(self, log_weights: Sequence[float]) -> list[float]:
        return stable_softmax(log_weights)

    def chi_square_p_value(self, chi_sq: float, dof: int) -> float:
        return chi_square_survival(chi_sq, dof)

    def posterior_from_log_likelihoods(
        self,
        log_likelihoods: Mapping[str, float],
        priors: Mapping[str, float] | None = None,
    ) -> dict[str, float]:
        active_priors = priors or self.policy.priors_map()
        return compute_posterior_risk(log_likelihoods, active_priors)

    def detect(
        self,
        layer_id: str,
        expected_ratios: dict[str, float],
        observed_counts: dict[str, int],
        override_log_likelihoods: dict[str, float] | None = None,
        policy_override: SRMPolicy | dict[str, Any] | None = None,
    ) -> SRMResult:
        if isinstance(policy_override, SRMPolicy):
            active_policy = policy_override
        elif isinstance(policy_override, dict):
            active_policy = SRMPolicy.from_dict(policy_override)
        else:
            active_policy = self.policy

        req = SRMCheckRequest(
            layer_id=layer_id,
            expected_ratios=expected_ratios,
            observed_counts=observed_counts,
            override_log_likelihoods=override_log_likelihoods,
        )
        return run_srm_detection(req, active_policy)
