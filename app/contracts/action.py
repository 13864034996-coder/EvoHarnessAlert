"""Action：Agent Loop 提出的下一步动作提案。

Loop 只能“提议”，不能执行。Harness 校验提案（白名单、预算、权限）后，
把合法的 tool_call 交给 Runtime；其余三种动作由 Harness 直接处理。
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import Field, model_validator

from app.contracts.common import WRITE_RISK_LEVELS, ContractModel, RiskLevel

# 工具名形如 elasticsearch.search_logs（命名空间.动作），也允许无命名空间的 rollback_release。
TOOL_NAME_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)?$"


class ActionType(str, Enum):
    TOOL_CALL = "tool_call"                    # 请求执行一个工具
    PUBLISH_ARTIFACT = "publish_artifact"      # 证据已足够，提交 Artifact 草稿
    PUBLISH_DECISION = "publish_decision"      # 仅 Coordinator：提交决策（CONCLUDE 时可附报告草稿）
    NEED_MORE_EVIDENCE = "need_more_evidence"  # 当前任务无法继续，说明缺口后结束
    ESCALATE_TO_HUMAN = "escalate_to_human"    # 需要人工介入


class ActionProposal(ContractModel):
    """模型按 JSON Schema 输出的单步决策。"""

    type: ActionType
    reason: str = Field(min_length=1, max_length=500, description="为什么要做这一步")
    tool: str | None = Field(default=None, pattern=TOOL_NAME_PATTERN)
    args: dict[str, Any] = Field(default_factory=dict)
    risk_level: RiskLevel = RiskLevel.R0
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    # publish_artifact 时携带 Artifact 草稿；Harness 再按 ArtifactV1 严格校验。
    artifact_draft: dict[str, Any] | None = None
    # publish_decision 时携带 CoordinatorDecision 草稿。
    decision_draft: dict[str, Any] | None = None
    # need_more_evidence / escalate_to_human 时说明缺什么。
    gaps: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_shape(self) -> "ActionProposal":
        if self.type is ActionType.TOOL_CALL:
            if not self.tool:
                raise ValueError("tool_call 必须指定 tool")
        elif self.tool is not None or self.args:
            raise ValueError(f"{self.type.value} 不能携带 tool/args")

        if self.type is ActionType.PUBLISH_ARTIFACT and not self.artifact_draft:
            raise ValueError("publish_artifact 必须携带 artifact_draft")
        if self.type is ActionType.PUBLISH_DECISION and not self.decision_draft:
            raise ValueError("publish_decision 必须携带 decision_draft")
        if self.type is not ActionType.PUBLISH_DECISION and self.decision_draft is not None:
            raise ValueError("只有 publish_decision 可以携带 decision_draft")
        if (self.type not in (ActionType.PUBLISH_ARTIFACT, ActionType.PUBLISH_DECISION)
                and self.artifact_draft is not None):
            raise ValueError("只有 publish_artifact / publish_decision 可以携带 artifact_draft")

        if self.type in (ActionType.NEED_MORE_EVIDENCE, ActionType.ESCALATE_TO_HUMAN) and not self.gaps:
            raise ValueError(f"{self.type.value} 必须说明 gaps")

        # R4 对 Agent 永久禁止：在合同层直接拒绝，Harness 无需再判断。
        if self.risk_level is RiskLevel.R4:
            raise ValueError("R4 动作禁止由 Agent 提出")
        # 有副作用的动作必须带幂等键，防止重试导致重复执行。
        if self.risk_level in WRITE_RISK_LEVELS and not self.idempotency_key:
            raise ValueError(f"{self.risk_level.value} 动作必须携带 idempotency_key")
        return self
