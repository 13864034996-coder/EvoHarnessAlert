"""处置闭环的合同：处置计划、Safety 审查、人工审批（文档 17.2、17.3、25.6、26 章）。

链路：Remediation Agent 产出 RemediationPlan
    -> Safety Agent 逐个动作审查，产出 SafetyDecision（APPROVE / NEEDS_HUMAN / REJECT）
    -> NEEDS_HUMAN 的动作由有权限的人类签发 ApprovalRecord（绑定 Incident、动作、幂等键、有效期）
    -> 执行器只执行被授权的动作 -> 恢复验证

模型只能“提议”和“审查”，真正放行写操作的是确定性规则 + 人工审批记录。
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, ClassVar, Literal

from pydantic import Field, model_validator

from app.contracts.common import ContractModel, RiskLevel

ACTION_ID_PATTERN = r"^act_[a-z0-9_]{1,32}$"


class VerificationCheck(ContractModel):
    """恢复验证：执行后用只读工具取数，按证据里的某个数值属性和阈值比较。"""

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    attribute: str = Field(min_length=1, description="证据 attributes 中的数值字段，如 current_ratio")
    comparator: Literal["<=", ">="]
    threshold: float
    description: str = Field(min_length=1, max_length=200)

    def passes(self, value: float) -> bool:
        return value <= self.threshold if self.comparator == "<=" else value >= self.threshold


class PlannedAction(ContractModel):
    action_id: str = Field(pattern=ACTION_ID_PATTERN)
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    risk_level: RiskLevel  # 模型自报；编排层会和工具注册表核对，低报直接驳回
    target: str = Field(min_length=1, description="动作作用的服务或实体")
    reason: str = Field(min_length=1, max_length=500)
    evidence_ids: tuple[str, ...] = Field(min_length=1)
    prechecks: tuple[str, ...] = Field(min_length=1)
    rollback: str = Field(min_length=1, max_length=500)
    expected_impact: str = Field(min_length=1, max_length=300)
    verification: tuple[VerificationCheck, ...] = Field(min_length=1, max_length=3)


class RemediationPlan(ContractModel):
    RECORD_TYPE: ClassVar[str] = "remediation_plan"

    schema_version: Literal["RemediationPlanV1"] = "RemediationPlanV1"
    decision_id: str = Field(min_length=1)    # 以下四个身份字段由 Harness 注入
    incident_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    producer_agent: str = Field(min_length=1)

    rationale: str = Field(min_length=1, max_length=1000)
    actions: tuple[PlannedAction, ...] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def _unique(self) -> "RemediationPlan":
        ids = [a.action_id for a in self.actions]
        if len(ids) != len(set(ids)):
            raise ValueError("action_id 重复")
        return self

    def action(self, action_id: str) -> PlannedAction | None:
        return next((a for a in self.actions if a.action_id == action_id), None)


class SafetyCheck(str, Enum):
    """文档 17.3 的 10 项审查。"""

    EVIDENCE_SUFFICIENT = "evidence_sufficient"              # 1 是否有足够证据支持动作
    TARGET_MATCHES_PROBLEM_HOST = "target_matches_problem"   # 2 目标是否与 Problem Host / 故障服务一致
    NOT_EVENT_HOST_MISJUDGED = "not_event_host_misjudged"    # 3 是否把 Event Host 误判为根因
    BLAST_RADIUS_ACCEPTABLE = "blast_radius_acceptable"      # 4 影响范围和爆炸半径
    NO_LOWER_RISK_ALTERNATIVE = "no_lower_risk_alternative"  # 5 是否存在更低风险替代方案
    ROLLBACK_AND_VERIFICATION = "rollback_and_verification"  # 6 是否有回滚和验证步骤
    CHANGE_WINDOW_OK = "change_window_ok"                    # 7 发布、维护窗口和审批状态
    CALLER_AUTHORIZED = "caller_authorized"                  # 8 调用者是否拥有对应权限
    PARAMS_SAFE = "params_safe"                              # 9 工具参数是否存在注入或越权
    RECOVERY_VERIFIABLE = "recovery_verifiable"              # 10 处置后能否客观验证恢复


class Verdict(str, Enum):
    APPROVE = "APPROVE"          # Safety 放行（只允许 R0-R2，且 R2 需在白名单内）
    NEEDS_HUMAN = "NEEDS_HUMAN"  # 必须人工审批
    REJECT = "REJECT"            # 驳回


class ActionReview(ContractModel):
    action_id: str = Field(pattern=ACTION_ID_PATTERN)
    verdict: Verdict
    checks: dict[SafetyCheck, bool]
    reasons: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _complete(self) -> "ActionReview":
        missing = set(SafetyCheck) - set(self.checks)
        if missing:
            raise ValueError(f"缺少审查项 {sorted(c.value for c in missing)}")
        failed = [c.value for c, ok in self.checks.items() if not ok]
        if failed and self.verdict is Verdict.APPROVE:
            raise ValueError(f"审查项 {failed} 未通过，不能 APPROVE")
        return self


class SafetyDecision(ContractModel):
    RECORD_TYPE: ClassVar[str] = "safety_review"

    schema_version: Literal["SafetyDecisionV1"] = "SafetyDecisionV1"
    decision_id: str = Field(min_length=1)
    incident_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    producer_agent: str = Field(min_length=1)

    plan_decision_id: str = Field(min_length=1)
    reviews: tuple[ActionReview, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> "SafetyDecision":
        ids = [r.action_id for r in self.reviews]
        if len(ids) != len(set(ids)):
            raise ValueError("同一动作被重复审查")
        return self

    def review(self, action_id: str) -> ActionReview | None:
        return next((r for r in self.reviews if r.action_id == action_id), None)


class ApprovalStatus(str, Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ApprovalRecord(ContractModel):
    """人工审批：批准的是“一次具体的动作”，不是给 Agent 永久授权（文档 26 章）。"""

    approval_id: str = Field(min_length=1)
    incident_id: str = Field(min_length=1)
    plan_decision_id: str = Field(min_length=1)
    action_id: str = Field(pattern=ACTION_ID_PATTERN)
    idempotency_key: str = Field(min_length=8)
    tool: str
    args_fingerprint: str = Field(min_length=1, description="批准时动作参数的指纹，执行时参数被改动则失效")
    risk_level: RiskLevel
    status: ApprovalStatus
    approver_id: str = Field(min_length=1)
    approver_roles: tuple[str, ...] = Field(min_length=1)
    decided_at: datetime
    expires_at: datetime
    comment: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _window(self) -> "ApprovalRecord":
        if self.expires_at <= self.decided_at:
            raise ValueError("expires_at 必须晚于 decided_at")
        return self
