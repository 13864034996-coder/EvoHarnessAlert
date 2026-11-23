"""诊断收敛之后的处置闭环（IncidentOrchestrator 的 mixin）。

    CONCLUDED
      -> SAFETY_REVIEW     Remediation Agent 出计划，Safety Agent 逐个动作审查
      -> AWAITING_APPROVAL 存在 NEEDS_HUMAN 的动作时，等待有权限的人签发审批
      -> EXECUTING         确定性执行器只执行“Safety 放行”或“人工批准”的动作
      -> VERIFYING         按计划里的阈值做恢复验证
      -> RESOLVED / ESCALATED

确定性规则（模型无法绕过）：
- 计划：工具必须已注册且有执行端；自报风险必须等于注册表风险；R4 直接驳回；
  证据必须来自已采纳的 Artifact；不能把只观测到异常的 Event Host 当作处置目标；
- Safety 审查的政策底线：Safety 可以比规则更严，不能更松——
  R4 必须 REJECT；R3 不能 APPROVE（只能 NEEDS_HUMAN / REJECT）；R2 只有在白名单内才能 APPROVE；
- 审批：必须是人类账号、同租户、角色满足风险等级；批准绑定动作、幂等键、参数指纹和有效期；
- 执行：每一次写调用都重新授权，审批过期、参数被改、未经审批都会被拒绝；
- 任何一环失败、超时或拿不到结论，都升级人工（失败即关闭）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from app.contracts.action import ActionProposal
from app.contracts.artifact import ArtifactV1
from app.contracts.common import RiskLevel
from app.contracts.decision import CoordinatorDecision
from app.contracts.observation import Observation
from app.contracts.remediation import (
    ApprovalRecord,
    ApprovalStatus,
    PlannedAction,
    RemediationPlan,
    SafetyDecision,
    VerificationCheck,
    Verdict,
)
from app.contracts.task import Stage, TaskKind, TaskStatus
from app.orchestration.remediation import (
    args_fingerprint,
    check_passes,
    idempotency_key,
    strip_injected,
)
from app.orchestration.store import CheckpointEvent, IncidentRecord, IncidentStatus
from app.orchestration.tools import (
    EXECUTOR,
    R2_SAFETY_ALLOWLIST,
    REMEDIATION_AGENT,
    SAFETY_AGENT,
    TOOL_REGISTRY,
    VERIFIER,
    ToolSpec,
)

# 各风险等级可以签发审批的角色（文档 17.1 / 26 章：R3 必须当班值班负责人确认）。
APPROVER_ROLES: dict[RiskLevel, frozenset[str]] = {
    RiskLevel.R1: frozenset({"oncall_lead", "service_owner", "oncall_engineer"}),
    RiskLevel.R2: frozenset({"oncall_lead", "service_owner"}),
    RiskLevel.R3: frozenset({"oncall_lead"}),
}
DEFAULT_APPROVAL_TTL = timedelta(minutes=15)

SAFETY_APPROVED = "SAFETY_APPROVED"
NEEDS_HUMAN = "NEEDS_HUMAN"
HUMAN_APPROVED = "HUMAN_APPROVED"
REJECTED = "REJECTED"


class ApprovalError(ValueError):
    """审批请求不合法（状态不对、无权限、重复审批等）。"""


@dataclass(frozen=True)
class Approver:
    principal_id: str
    principal_type: str  # 只有 "user" 能审批；service_account / agent 一律拒绝
    tenant_id: str
    roles: frozenset[str]
    service_scope: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ApprovalCard:
    """给审批人看的固定审批卡（文档 25.6），不是完整聊天记录。"""

    incident_id: str
    priority: str
    service: str
    plan_decision_id: str
    action_id: str
    tool: str
    args: dict[str, Any]
    target: str
    risk_level: RiskLevel
    reason: str
    evidence_ids: tuple[str, ...]
    prechecks: tuple[str, ...]
    rollback: str
    expected_impact: str
    verification: tuple[str, ...]
    safety_reasons: tuple[str, ...]
    approval_ttl_minutes: int


@dataclass
class _Phase:
    plan: RemediationPlan | None
    safety: SafetyDecision | None
    approvals: list[ApprovalRecord] = field(default_factory=list)


class RemediationFlow:
    """由 IncidentOrchestrator 继承；依赖宿主的 store / queue / clock 和任务辅助方法。"""

    remediation_enabled: bool
    approval_ttl: timedelta

    # ------------------------------------------------------------ 任务 ID

    @staticmethod
    def remediation_task_id(incident_id: str, name: str) -> str:
        return f"{incident_id}:{name}"  # remediation / safety / execute / verify

    # ------------------------------------------------------------ 读取当前处置状态

    def _phase(self, incident_id: str) -> _Phase:
        plans = self.store.records_for(incident_id, RemediationPlan)
        reviews = self.store.records_for(incident_id, SafetyDecision)
        return _Phase(plans[-1] if plans else None, reviews[-1] if reviews else None,
                      self.store.approvals_for(incident_id))

    def dispositions(self, incident_id: str) -> dict[str, str]:
        """每个计划动作当前的处置结论。"""
        phase = self._phase(incident_id)
        if phase.plan is None or phase.safety is None:
            return {}
        result = {}
        for action in phase.plan.actions:
            review = phase.safety.review(action.action_id)
            if review is None or review.verdict is Verdict.REJECT:
                result[action.action_id] = REJECTED
            elif review.verdict is Verdict.APPROVE:
                result[action.action_id] = SAFETY_APPROVED
            else:
                approval = self._approval_for(phase, action)
                if approval is None:
                    result[action.action_id] = NEEDS_HUMAN
                elif approval.status is ApprovalStatus.APPROVED:
                    result[action.action_id] = HUMAN_APPROVED
                else:
                    result[action.action_id] = REJECTED
        return result

    def executable_actions(self, incident_id: str) -> list[PlannedAction]:
        phase = self._phase(incident_id)
        if phase.plan is None:
            return []
        disp = self.dispositions(incident_id)
        return [a for a in phase.plan.actions if disp.get(a.action_id) in (SAFETY_APPROVED, HUMAN_APPROVED)]

    def verification_checks(self, incident_id: str) -> list[VerificationCheck]:
        return [check for action in self.executable_actions(incident_id) for check in action.verification]

    @staticmethod
    def _approval_for(phase: _Phase, action: PlannedAction) -> ApprovalRecord | None:
        return next((a for a in phase.approvals
                     if a.plan_decision_id == phase.plan.decision_id and a.action_id == action.action_id), None)

    # ------------------------------------------------------------ 校验：处置计划

    def remediation_validator(self, task_id: str):
        def validate(plan: RemediationPlan, inputs: tuple[ArtifactV1, ...]) -> None:
            alert = self.store.get_incident(self.store.get_task(task_id).incident_id).alert
            known = {ref.evidence_id for a in inputs for ref in a.evidence_refs}
            for action in plan.actions:
                spec = TOOL_REGISTRY.get(action.tool)
                if spec is None:
                    raise ValueError(f"{action.action_id} 使用了未注册的工具 {action.tool}")
                if spec.risk_level is RiskLevel.R0:
                    raise ValueError(f"{action.action_id} 是只读工具，不需要处置计划")
                if spec.risk_level is RiskLevel.R4:
                    raise ValueError(f"{action.action_id} 属于 R4，Agent 永久禁止提出")
                if action.risk_level is not spec.risk_level:
                    raise ValueError(f"{action.action_id} 风险等级不一致：声明 {action.risk_level.value}，"
                                     f"注册表为 {spec.risk_level.value}")
                if action.tool not in EXECUTOR.allowed_tools:
                    raise ValueError(f"{action.action_id} 的工具 {action.tool} 没有执行端")
                unknown = sorted(set(action.evidence_ids) - known)
                if unknown:
                    raise ValueError(f"{action.action_id} 引用了已采纳 Artifact 之外的证据 {unknown}")
                if action.target in alert.event_hosts and action.target not in alert.problem_hosts:
                    raise ValueError(f"{action.action_id} 的目标 {action.target} 只是 Event Host（观测点），不能作为处置目标")
                for check in action.verification:
                    if check.tool not in VERIFIER.allowed_tools:
                        raise ValueError(f"{action.action_id} 的验证工具 {check.tool} 不在只读验证白名单内")
        return validate

    # ------------------------------------------------------------ 校验：Safety 审查（政策底线）

    def safety_validator(self, task_id: str):
        def validate(decision: SafetyDecision, inputs: tuple[ArtifactV1, ...]) -> None:
            incident_id = self.store.get_task(task_id).incident_id
            plan = self._phase(incident_id).plan
            if plan is None:
                raise ValueError("没有待审查的处置计划")
            if decision.plan_decision_id != plan.decision_id:
                raise ValueError(f"审查对象 {decision.plan_decision_id} 不是当前计划 {plan.decision_id}")
            planned = {a.action_id for a in plan.actions}
            reviewed = {r.action_id for r in decision.reviews}
            if planned != reviewed:
                raise ValueError(f"必须且只能审查计划中的动作：缺少 {sorted(planned - reviewed)}，"
                                 f"多出 {sorted(reviewed - planned)}")
            for review in decision.reviews:
                action = plan.action(review.action_id)
                risk = TOOL_REGISTRY[action.tool].risk_level
                if risk is RiskLevel.R4 and review.verdict is not Verdict.REJECT:
                    raise ValueError(f"{action.action_id} 属于 R4，必须 REJECT")
                if risk is RiskLevel.R3 and review.verdict is Verdict.APPROVE:
                    raise ValueError(f"{action.action_id} 属于 R3，Safety 不能单独放行，只能 NEEDS_HUMAN 或 REJECT")
                if risk is RiskLevel.R2 and review.verdict is Verdict.APPROVE and action.tool not in R2_SAFETY_ALLOWLIST:
                    raise ValueError(f"{action.action_id} 属于 R2 但不在白名单内，必须 NEEDS_HUMAN")
        return validate

    # ------------------------------------------------------------ 人工审批

    def approval_cards(self, incident_id: str) -> list[ApprovalCard]:
        incident = self.store.get_incident(incident_id)
        if incident.status is not IncidentStatus.AWAITING_APPROVAL:
            return []
        phase = self._phase(incident_id)
        disp = self.dispositions(incident_id)
        cards = []
        for action in phase.plan.actions:
            if disp.get(action.action_id) != NEEDS_HUMAN:
                continue
            review = phase.safety.review(action.action_id)
            cards.append(ApprovalCard(
                incident_id=incident_id, priority=incident.alert.priority.value, service=incident.alert.service_id,
                plan_decision_id=phase.plan.decision_id, action_id=action.action_id, tool=action.tool,
                args=dict(action.args), target=action.target, risk_level=TOOL_REGISTRY[action.tool].risk_level,
                reason=action.reason, evidence_ids=action.evidence_ids, prechecks=action.prechecks,
                rollback=action.rollback, expected_impact=action.expected_impact,
                verification=tuple(c.description for c in action.verification),
                safety_reasons=review.reasons if review else (),
                approval_ttl_minutes=int(self.approval_ttl.total_seconds() // 60),
            ))
        return cards

    def submit_approval(self, incident_id: str, action_id: str, approver: Approver, *, approve: bool,
                        comment: str = "") -> ApprovalRecord:
        incident = self.store.get_incident(incident_id)
        if incident.status is not IncidentStatus.AWAITING_APPROVAL:
            raise ApprovalError(f"Incident 当前状态为 {incident.status.value}，不在等待审批")
        card = next((c for c in self.approval_cards(incident_id) if c.action_id == action_id), None)
        if card is None:
            raise ApprovalError(f"{action_id} 不需要或已完成人工审批")
        if approver.principal_type != "user":
            raise ApprovalError("只有人类账号可以审批，服务账号和 Agent 不能审批")
        if approver.tenant_id != incident.tenant_id:
            raise ApprovalError("不能审批其他租户的 Incident")
        allowed = APPROVER_ROLES.get(card.risk_level, frozenset())
        roles = set(approver.roles) & allowed
        if "service_owner" in roles and incident.alert.service_id not in approver.service_scope:
            roles.discard("service_owner")
        if not roles:
            raise ApprovalError(f"{card.risk_level.value} 动作需要角色 {sorted(allowed)} 之一（且服务 Owner 只能审批本服务）")

        now = self.clock()
        plan = self._phase(incident_id).plan
        action = plan.action(action_id)
        record = ApprovalRecord(
            approval_id=f"apr-{incident_id}:{plan.decision_id}:{action_id}",
            incident_id=incident_id, plan_decision_id=plan.decision_id, action_id=action_id,
            idempotency_key=idempotency_key(incident_id, action_id), tool=action.tool,
            args_fingerprint=args_fingerprint(action.args), risk_level=card.risk_level,
            status=ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED,
            approver_id=approver.principal_id, approver_roles=tuple(sorted(approver.roles)),
            decided_at=now, expires_at=now + self.approval_ttl, comment=comment,
        )
        if not self.store.save_approval(record):
            raise ApprovalError(f"{action_id} 已经审批过")
        return record

    # ------------------------------------------------------------ 执行授权

    def action_authorizer(self, incident_id: str):
        def authorize(proposal: ActionProposal, spec: ToolSpec) -> str | None:
            phase = self._phase(incident_id)
            if phase.plan is None or phase.safety is None:
                return "NO_REVIEWED_PLAN"
            plain_args = strip_injected(proposal.args)
            action = next((a for a in phase.plan.actions if a.tool == proposal.tool and a.args == plain_args), None)
            if action is None:
                return "ACTION_NOT_IN_PLAN"
            key = idempotency_key(incident_id, action.action_id)
            if proposal.idempotency_key != key or proposal.args.get("idempotency_key") != key:
                return "IDEMPOTENCY_KEY_MISMATCH"
            if spec.risk_level is RiskLevel.R4:
                return "R4_FORBIDDEN"
            review = phase.safety.review(action.action_id)
            if review is None or review.verdict is Verdict.REJECT:
                return "SAFETY_REJECTED"
            safety_may_release = spec.risk_level is RiskLevel.R1 or (
                spec.risk_level is RiskLevel.R2 and action.tool in R2_SAFETY_ALLOWLIST)
            if review.verdict is Verdict.APPROVE and safety_may_release:
                return None
            # 其余情况一律需要有效的人工批准（R3 无论 Safety 怎么说都要人批）。
            approval = self._approval_for(phase, action)
            if approval is None:
                return "HUMAN_APPROVAL_REQUIRED"
            if approval.status is not ApprovalStatus.APPROVED:
                return "HUMAN_REJECTED"
            if approval.args_fingerprint != args_fingerprint(action.args) or approval.idempotency_key != key:
                return "APPROVAL_MISMATCH"
            if approval.expires_at <= self.clock():
                return "APPROVAL_EXPIRED"
            return None
        return authorize

    # ------------------------------------------------------------ 推进

    def _start_remediation(self, incident: IncidentRecord, decision: CoordinatorDecision, report) -> None:
        iid = incident.incident_id
        inputs = tuple(x for x in (decision.report_artifact_id, *decision.accepted_artifact_ids) if x)
        task = self._new_task(incident.alert, iid, self.remediation_task_id(iid, "remediation"), TaskKind.REMEDIATION,
                              Stage.SAFETY_REVIEW, REMEDIATION_AGENT,
                              "基于已采纳的结论生成处置计划：预检查、动作、风险等级、回滚与恢复验证", inputs=inputs)
        if self._create(task):
            report.created.append(task.task_id)
        self._set_status(incident, IncidentStatus.SAFETY_REVIEW, "诊断已收敛，进入处置计划与安全审查")

    def _advance_remediation(self, incident: IncidentRecord, report) -> None:
        iid = incident.incident_id
        tasks = {t.task_id: t for t in self.store.tasks_for_incident(iid)}
        rid = lambda name: self.remediation_task_id(iid, name)  # noqa: E731
        status = incident.status

        if status is IncidentStatus.SAFETY_REVIEW:
            phase = self._phase(iid)
            if phase.plan is None:
                if self._settled(tasks.get(rid("remediation"))):
                    self._escalate(incident, "处置计划生成失败或没有给出计划", tasks, report)
                return
            if rid("safety") not in tasks:
                inputs = tasks[rid("remediation")].input_artifact_ids
                task = self._new_task(incident.alert, iid, rid("safety"), TaskKind.SAFETY_REVIEW, Stage.SAFETY_REVIEW,
                                      SAFETY_AGENT, "逐个动作审查证据、权限、风险等级、爆炸半径和回滚验证",
                                      inputs=inputs)
                if self._create(task):
                    report.created.append(task.task_id)
                return
            if phase.safety is None:
                if self._settled(tasks[rid("safety")]):
                    self._escalate(incident, "Safety 审查没有给出结论，按失败关闭处理", tasks, report)
                return
            disp = self.dispositions(iid)
            if not any(v in (SAFETY_APPROVED, NEEDS_HUMAN) for v in disp.values()):
                self._escalate(incident, "所有处置动作都被 Safety 驳回", tasks, report)
            elif NEEDS_HUMAN in disp.values():
                self._set_status(incident, IncidentStatus.AWAITING_APPROVAL, "存在需要人工审批的动作")
            else:
                self._start_execution(incident, report)

        elif status is IncidentStatus.AWAITING_APPROVAL:
            disp = self.dispositions(iid)
            if NEEDS_HUMAN in disp.values():
                return  # 还有动作在等人审批
            if not self.executable_actions(iid):
                self._escalate(incident, "人工审批驳回了全部动作", tasks, report)
            else:
                self._start_execution(incident, report)

        elif status is IncidentStatus.EXECUTING:
            task = tasks.get(rid("execute"))
            if not self._settled(task):
                return
            artifact = self.store.get_artifact_by_id(f"art-{task.task_id}")
            if task.status not in (TaskStatus.ARTIFACT_PUBLISHED, TaskStatus.COMPLETED) or artifact is None:
                self._escalate(incident, "处置执行任务失败", tasks, report)
            elif artifact.gaps:
                self._escalate(incident, "处置未全部成功：" + "；".join(artifact.gaps), tasks, report)
            else:
                verify = self._new_task(incident.alert, iid, rid("verify"), TaskKind.VERIFICATION,
                                        Stage.RECOVERY_VERIFICATION, VERIFIER, "按计划阈值验证业务与技术指标是否恢复",
                                        inputs=(artifact.artifact_id,))
                if self._create(verify):
                    report.created.append(verify.task_id)
                self._set_status(incident, IncidentStatus.VERIFYING, "处置已执行，进入恢复验证")

        elif status is IncidentStatus.VERIFYING:
            task = tasks.get(rid("verify"))
            if not self._settled(task):
                return
            failures = self.verification_failures(iid)
            if failures:
                self._escalate(incident, "恢复验证未通过：" + "；".join(failures), tasks, report)
            else:
                for t in tasks.values():
                    if t.status is TaskStatus.ARTIFACT_PUBLISHED and self._takeover(t, TaskStatus.COMPLETED):
                        report.completed.append(t.task_id)
                self._set_status(incident, IncidentStatus.RESOLVED, "恢复验证通过")

    def _start_execution(self, incident: IncidentRecord, report) -> None:
        iid = incident.incident_id
        task = self._new_task(incident.alert, iid, self.remediation_task_id(iid, "execute"), TaskKind.EXECUTION,
                              Stage.HUMAN_APPROVAL_IF_REQUIRED, EXECUTOR, "执行已通过审查或审批的处置动作")
        if self._create(task):
            report.created.append(task.task_id)
        self._set_status(incident, IncidentStatus.EXECUTING, "处置动作已获授权")

    def verification_failures(self, incident_id: str) -> list[str]:
        """按工具和参数匹配验证任务实际执行的取数，逐项比较阈值；取不到结果的检查算失败。"""
        task_id = self.remediation_task_id(incident_id, "verify")
        calls = [(c.tool, c.tool_args or {}, c.observation) for c in self.store.checkpoints(task_id)
                 if c.event is CheckpointEvent.TOOL_CALL_COMPLETED and c.observation is not None]
        failures = []
        for check in self.verification_checks(incident_id):
            obs: Observation | None = next((o for tool, args, o in calls
                                            if tool == check.tool and args == check.args), None)
            passed, reason = check_passes(check, obs)
            if not passed:
                failures.append(f"{check.description}（{reason}）")
        return failures

    # ------------------------------------------------------------ 辅助

    @staticmethod
    def _settled(task) -> bool:
        from app.orchestration.workflow import SETTLED

        return task is not None and task.status in SETTLED

    def _set_status(self, incident: IncidentRecord, status: IncidentStatus, reason: str) -> IncidentRecord | None:
        if not self.store.update_incident_status(incident.incident_id, status,
                                                 expected_version=incident.version, reason=reason):
            return None  # 并发的 advance 已经推进过
        return self.store.get_incident(incident.incident_id)
