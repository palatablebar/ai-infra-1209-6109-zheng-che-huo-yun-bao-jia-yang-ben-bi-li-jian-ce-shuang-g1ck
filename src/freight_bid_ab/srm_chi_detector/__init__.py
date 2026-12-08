"""Sample Ratio Mismatch (SRM) 皮尔逊卡方检验与稳定后验风险评分子包。"""

from .contracts import (
    ArmSRMDetail,
    SRMCheckRequest,
    SRMPolicy,
    SRMResult,
)
from .service import SRMChiDetectorService

__all__ = [
    "ArmSRMDetail",
    "SRMCheckRequest",
    "SRMChiDetectorService",
    "SRMPolicy",
    "SRMResult",
]
