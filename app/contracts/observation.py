"""Observation：Runtime 执行一个已批准动作后的结构化结果。

Runtime 只返回结果，不修改 Incident / Task 状态，也不判断证据是否构成根因。
成功、超时、权限拒绝、脏数据都统一成 Observation，交回 Harness 和 Loop 决策。
"""

from __future__ import annotations

from enum import Enum

from pydantic import Field, model_validator

from app.contracts.common import ContractModel
from app.contracts.evidence import EvidenceRecord


class ObservationStatus(str, Enum):
    SUCCESS = "success"
    TIMEOUT = "timeout"
    DENIED = "denied"                    # 权限或白名单拒绝
    INVALID_DATA = "invalid_data"        # 工具返回结构不合法
    ERROR = "error"                      # 其他执行错误
    BUDGET_EXCEEDED = "budget_exceeded"


class RuntimeMeta(ContractModel):
    duration_ms: int = Field(ge=0)
    sandbox_id: str | None = None
    truncated: bool = False  # 结果是否因大小上限被截断


class Observation(ContractModel):
    tool: str
    status: ObservationStatus
    summary: str = Field(min_length=1, max_length=1000)
    evidence: tuple[EvidenceRecord, ...] = ()
    error_code: str | None = None
    retryable: bool = False
    runtime_meta: RuntimeMeta

    @model_validator(mode="after")
    def _check_status(self) -> "Observation":
        if self.status is ObservationStatus.SUCCESS:
            if self.error_code is not None:
                raise ValueError("success 不能携带 error_code")
        else:
            if not self.error_code:
                raise ValueError(f"{self.status.value} 必须携带 error_code")
            # 失败的执行不能产出证据，避免把半成品当事实。
            if self.evidence:
                raise ValueError("非 success 的 Observation 不能携带 evidence")

        ids = [item.evidence_id for item in self.evidence]
        if len(ids) != len(set(ids)):
            raise ValueError("同一 Observation 内 evidence_id 重复")
        return self
