"""IncidentOrchestrator：固定生命周期 Workflow + Coordinator 规划 + 动态 Claim。

职责划分（文档 4.2、8.5、13.5）：
- Coordinator（Agent）只提出决策：PLAN / REQUEST_EVIDENCE / CONCLUDE / ESCALATE；
- 本类（Harness 的多任务部分）用确定性规则校验决策，并把决策落成任务、推进 Incident；
- Worker 认领任务执行，彼此只通过 Artifact 交接。

确定性规则：
- 路由：每类告警必须创建哪些 Skill（文档 13.5 表格），Coordinator 不能漏；
- 扇出：首轮最多 impact_verification 个任务，追加轮最多 root_cause_verification 个；
- 预算：已完成任务的实际 Token + 未完成任务的上限 + 新任务上限 + 下一次汇总预留 ≤ Incident 预算；
- 次数：每个 Incident 最多运行 3 次 Coordinator（文档 9.3）；
- 失败兜底：规划失败时用“只含必选 Skill”的默认计划；汇总失败或次数用尽时升级人工。

advance() 是幂等的：任务 ID 由 Incident、轮次和计划内 key 确定，重复调用不会重复建任务；
对已有任务的状态修改都先拿新的 fencing token 再接管写入，并发调用时只有一方生效。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from app.contracts.artifact import ArtifactV1
from app.contracts.common import AlertType, Severity
from app.contracts.decision import CoordinatorDecision, DecisionKind, PlannedTask, SkillName
from app.contracts.replay import AlertSnapshot
from app.contracts.task import Stage, Task, TaskBudget, TaskKind, TaskStatus
from app.orchestration.loop import AgentLoop
from app.orchestration.store import IncidentRecord, IncidentStatus, RunStore, StaleFence
from app.orchestration.remediation import ExecutionLoop, VerificationLoop
from app.orchestration.remediation_flow import DEFAULT_APPROVAL_TTL, RemediationFlow
from app.orchestration.tools import (
    CAPABILITY_PROFILES,
    COORDINATOR,
    COORDINATOR_SYNTHESIS_BUDGET,
    PROFILES_BY_VERSION,
    profile_for_version,
    ROLE_EXECUTOR,
    ROLE_REMEDIATION,
    ROLE_SAFETY,
    ROLE_VERIFIER,
    SKILL_PROFILES,
    AgentProfile,
)
from app.orchestration.worker import Resolver, TaskAssignment, TaskQueue, _ms

# 文档 0 章 orchestration.max_parallel_evidence_tasks：(首轮影响核验, 追加轮根因核验)
MAX_PARALLEL: dict[Severity, tuple[int, int]] = {
    # 1.4.0：首轮上限必须不小于路由规则可能要求的必选 Skill 数（P1 最多 4 个，P2/P3 最多 3 个），
    # 否则 Coordinator 的合规计划必然被拒、只能走兜底计划。由 tests/test_config_invariants.py 保证。
    Severity.P0: (4, 5), Severity.P1: (4, 4), Severity.P2: (3, 2), Severity.P3: (3, 2),
}
# 文档 0 章 incident_priority：(输入 Token, 输出 Token)
INCIDENT_BUDGET: dict[Severity, tuple[int, int]] = {
    # 1.4.0：按“首轮最坏情况（上限个最贵任务 + 规划 + 汇总预留，全部按任务上限计）”定额，
    # 由 tests/test_config_invariants.py 保证。原 P1/P2/P3 值连必选 Skill 都放不下。
    Severity.P0: (120_000, 18_000), Severity.P1: (80_000, 13_000),
    Severity.P2: (60_000, 11_000), Severity.P3: (60_000, 11_000),
}
MAX_COORDINATOR_RUNS = 3
# 编排配置版本：任何预算 / 上限的修改都要提升版本并在 docs/config-changelog.md 记录原因（文档 0 章）。
ORCHESTRATION_CONFIG_VERSION = "1.4.0"

DONE = frozenset({TaskStatus.ARTIFACT_PUBLISHED, TaskStatus.COMPLETED})
FAILED_FINAL = frozenset({TaskStatus.DEAD_LETTER, TaskStatus.CANCELLED})
SETTLED = DONE | FAILED_FINAL
COORDINATOR_KINDS = frozenset({TaskKind.PLANNING, TaskKind.SYNTHESIS})
FALLBACK_PRODUCER = "orchestrator-fallback"


# ---------------------------------------------------------------- 路由规则

@dataclass(frozen=True)
class Routing:
    required: frozenset[SkillName]


def route(alert: AlertSnapshot) -> Routing:
    """文档 13.5：按告警类型、优先级和可机械判断的条件确定必选 Skill。

    “存在发布/配置事件”用 change_ids 判断，“存在异常实例”用 problem_hosts 判断；
    其余 Skill 由 Coordinator 按需追加。
    """
    high = alert.priority in (Severity.P0, Severity.P1)
    has_change = bool(alert.change_ids)
    has_hosts = bool(alert.problem_hosts)
    S = SkillName
    if alert.alert_type is AlertType.PROBLEM:
        required = {S.PROBLEM} | ({S.BUSINESS} if high else set())
        required |= {S.EVENT} if has_change else set()
        required |= {S.HOST} if has_hosts and high else set()
    elif alert.alert_type is AlertType.EVENT:
        required = {S.EVENT, S.PROBLEM} | ({S.BUSINESS} if high else set())
        required |= {S.HOST} if has_hosts and high else set()
    elif alert.alert_type is AlertType.BUSINESS:
        required = {S.BUSINESS, S.PROBLEM} | ({S.EVENT} if has_change else set())
    else:  # HOST
        required = {S.HOST} | ({S.PROBLEM} if high else set()) | ({S.EVENT} if has_change else set())
        required |= {S.BUSINESS} if alert.priority is Severity.P0 else set()
    return Routing(frozenset(required))


def default_plan(alert: AlertSnapshot) -> tuple[PlannedTask, ...]:
    return tuple(
        PlannedTask(key=s.value, kind=TaskKind.SKILL, skill=s, goal=f"{s.value} Skill 首轮取证：{alert.title}")
        for s in sorted(route(alert).required, key=lambda x: x.value)
    )


# ---------------------------------------------------------------- 编排

@dataclass
class AdvanceReport:
    created: list[str] = field(default_factory=list)
    unblocked: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    fallback_plan: bool = False
    status: IncidentStatus | None = None


LoopFactory = Callable[[Task, AgentProfile], AgentLoop]


REMEDIATION_STATUSES = frozenset({
    IncidentStatus.SAFETY_REVIEW, IncidentStatus.AWAITING_APPROVAL,
    IncidentStatus.EXECUTING, IncidentStatus.VERIFYING,
})


class IncidentOrchestrator(RemediationFlow):
    def __init__(self, store: RunStore, queue: TaskQueue, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 remediation_enabled: bool = False,
                 approval_ttl: timedelta = DEFAULT_APPROVAL_TTL,
                 skill_router: Callable[[str, AgentProfile], AgentProfile] | None = None):
        """remediation_enabled=False 对应文档 22 章“第一阶段只读诊断”：诊断收敛（CONCLUDED）即结束。"""
        self.store = store
        self.queue = queue
        self.clock = clock
        self.remediation_enabled = remediation_enabled
        self.approval_ttl = approval_ttl
        # 灰度路由：给定 Incident 和当前激活版本，返回本次要用的 Skill 版本（自进化灰度用）。
        self.skill_router = skill_router

    # ------------------------------------------------------------ 入口

    def open_incident(self, alert: AlertSnapshot) -> str:
        """冻结告警快照、创建 Incident 和规划任务。重复调用返回同一个 Incident。"""
        incident_id = f"inc-{alert.alert_id}"
        self.store.create_incident(IncidentRecord(
            incident_id=incident_id, tenant_id=alert.tenant_id, alert=alert,
            status=IncidentStatus.INVESTIGATING, version=1, created_at=self.clock(),
        ))
        self._create(self._new_task(alert, incident_id, self.plan_task_id(incident_id), TaskKind.PLANNING,
                                    Stage.COORDINATOR_PLANNING, COORDINATOR,
                                    f"为 {alert.alert_type.value} {alert.priority.value} 告警制定首轮取证计划"))
        return incident_id

    @staticmethod
    def plan_task_id(incident_id: str) -> str:
        return f"{incident_id}:plan"

    def resolver(self, loop_factory: LoopFactory) -> Resolver:
        """给 Worker 用：根据任务找到告警快照、Agent 档案、Loop，以及 Coordinator 的决策校验器。"""

        def resolve(task: Task) -> TaskAssignment:
            profile = profile_for_version(task.skill_version)
            alert = self.store.get_incident(task.incident_id).alert
            iid = task.incident_id
            # 执行器和验证器是确定性的：动作和阈值来自已审查/审批的计划，不交给模型。
            if profile.role == ROLE_EXECUTOR:
                return TaskAssignment(alert, profile, ExecutionLoop(iid, self.executable_actions(iid)),
                                      action_authorizer=self.action_authorizer(iid))
            if profile.role == ROLE_VERIFIER:
                return TaskAssignment(alert, profile, VerificationLoop(self.verification_checks(iid)))
            if task.kind in COORDINATOR_KINDS:
                validator = self.decision_validator(task.task_id)
            elif profile.role == ROLE_REMEDIATION:
                validator = self.remediation_validator(task.task_id)
            elif profile.role == ROLE_SAFETY:
                validator = self.safety_validator(task.task_id)
            else:
                validator = None
            return TaskAssignment(alert, profile, loop_factory(task, profile), validator)

        return resolve

    # ------------------------------------------------------------ 决策校验

    def decision_validator(self, task_id: str):
        def validate(decision: CoordinatorDecision, inputs: tuple[ArtifactV1, ...]) -> None:
            task = self.store.get_task(task_id)
            incident = self.store.get_incident(task.incident_id)
            if task.kind is TaskKind.PLANNING and decision.kind not in (DecisionKind.PLAN, DecisionKind.ESCALATE):
                raise ValueError("规划任务只能产出 PLAN 或 ESCALATE")
            if task.kind is TaskKind.SYNTHESIS and decision.kind is DecisionKind.PLAN:
                raise ValueError("汇总任务不能产出 PLAN，追加取证请用 REQUEST_EVIDENCE")
            if decision.kind in (DecisionKind.PLAN, DecisionKind.REQUEST_EVIDENCE):
                self._check_plan(incident, decision.tasks, first_round=decision.kind is DecisionKind.PLAN)
        return validate

    def _check_plan(self, incident: IncidentRecord, tasks: tuple[PlannedTask, ...], *, first_round: bool) -> None:
        alert = incident.alert
        for t in tasks:
            if t.kind is TaskKind.EVIDENCE and t.capability not in CAPABILITY_PROFILES:
                raise ValueError(f"能力 {t.capability.value} 没有可用的专家 Agent")

        if first_round:
            missing = route(alert).required - {t.skill for t in tasks if t.skill}
            if missing:
                raise ValueError(f"缺少必选 Skill: {sorted(s.value for s in missing)}")

        limit = MAX_PARALLEL[alert.priority][0 if first_round else 1]
        if len(tasks) > limit:
            raise ValueError(f"本轮任务数 {len(tasks)} 超过 {alert.priority.value} 上限 {limit}")

        existing = self.store.tasks_for_incident(incident.incident_id)
        if not first_round:
            seen = {(t.skill_version, t.capability, t.goal) for t in existing}
            for t in tasks:
                if (self._profile(t).skill_version, t.capability, t.goal) in seen:
                    raise ValueError(f"任务 {t.key} 与已有任务重复")
            runs = sum(1 for t in existing if t.kind in COORDINATOR_KINDS)
            if runs >= MAX_COORDINATOR_RUNS:
                raise ValueError(f"Coordinator 已运行 {runs} 次，无法再汇总新一轮结果，只能 CONCLUDE 或 ESCALATE")

        used_in, used_out = self._token_commitment(existing)
        # 每一轮结束都要再跑一次汇总，所以预留一份汇总预算。
        new_in = sum(self._profile(t).budget.input_tokens for t in tasks) + COORDINATOR_SYNTHESIS_BUDGET.input_tokens
        new_out = sum(self._profile(t).budget.output_tokens for t in tasks) + COORDINATOR_SYNTHESIS_BUDGET.output_tokens
        cap_in, cap_out = INCIDENT_BUDGET[alert.priority]
        if used_in + new_in > cap_in or used_out + new_out > cap_out:
            raise ValueError(
                f"超出 Incident Token 预算：输入 {used_in}+{new_in}/{cap_in}，输出 {used_out}+{new_out}/{cap_out}"
            )

    def _token_commitment(self, tasks: list[Task]) -> tuple[int, int]:
        """已结束任务按实际用量，未结束任务按预算上限计。"""
        total_in = total_out = 0
        for t in tasks:
            if t.status in SETTLED:
                usage = self.token_usage(t.task_id)
                total_in += usage[0]
                total_out += usage[1]
            else:
                total_in += t.budget.input_tokens
                total_out += t.budget.output_tokens
        return total_in, total_out

    def token_usage(self, task_id: str) -> tuple[int, int]:
        checkpoints = self.store.checkpoints(task_id)
        if not checkpoints:
            return 0, 0
        usage = checkpoints[-1].usage
        return usage["input_tokens"], usage["output_tokens"]

    @staticmethod
    def _profile(planned: PlannedTask) -> AgentProfile:
        return SKILL_PROFILES[planned.skill] if planned.kind is TaskKind.SKILL else CAPABILITY_PROFILES[planned.capability]

    # ------------------------------------------------------------ 推进

    def advance(self, incident_id: str) -> AdvanceReport:
        report = AdvanceReport()
        incident = self.store.get_incident(incident_id)
        report.status = incident.status
        if incident.status in REMEDIATION_STATUSES:
            self._advance_remediation(incident, report)
            report.status = self.store.get_incident(incident_id).status
            return report
        if incident.status is not IncidentStatus.INVESTIGATING:
            return report

        tasks = {t.task_id: t for t in self.store.tasks_for_incident(incident_id)}
        decisions = self.store.decisions_for(incident_id)

        for d in decisions:
            if d.kind is DecisionKind.CONCLUDE:
                return self._conclude(incident, d, tasks, report)
            if d.kind is DecisionKind.ESCALATE:
                return self._escalate(incident, f"Coordinator 升级：{d.rationale}", tasks, report)

        plans = [d for d in decisions if d.kind in (DecisionKind.PLAN, DecisionKind.REQUEST_EVIDENCE)]
        plan_task = tasks.get(self.plan_task_id(incident_id))
        if not plans and plan_task is not None and self._settled_without_decision(plan_task, decisions):
            plans = [self._fallback_plan(incident)]
            report.fallback_plan = True

        for round_no, decision in enumerate(plans, start=1):
            self._materialize(incident, round_no, decision, tasks, report)
        tasks = {t.task_id: t for t in self.store.tasks_for_incident(incident_id)}

        self._unblock(tasks, report)
        tasks = {t.task_id: t for t in self.store.tasks_for_incident(incident_id)}

        if plans:
            self._maybe_synthesize(incident, len(plans), tasks, decisions, report)
        report.status = self.store.get_incident(incident_id).status
        return report

    def _settled_without_decision(self, task: Task, decisions: list[CoordinatorDecision]) -> bool:
        has_decision = any(d.task_id == task.task_id for d in decisions)
        return task.status in SETTLED and not has_decision

    def _fallback_plan(self, incident: IncidentRecord) -> CoordinatorDecision:
        decision = CoordinatorDecision(
            decision_id=f"dec-{incident.incident_id}:fallback-plan",
            incident_id=incident.incident_id,
            task_id=self.plan_task_id(incident.incident_id),
            producer_agent=FALLBACK_PRODUCER,
            kind=DecisionKind.PLAN,
            rationale="Coordinator 规划失败，按路由规则使用只含必选 Skill 的默认计划",
            tasks=default_plan(incident.alert),
        )
        self.store.save_decision(decision)
        return decision

    def _materialize(self, incident: IncidentRecord, round_no: int, decision: CoordinatorDecision,
                     tasks: dict[str, Task], report: AdvanceReport) -> None:
        prefix = f"{incident.incident_id}:r{round_no}:"
        # 追加轮的任务可以读取到目前为止已发布的全部 Artifact（汇总任务看到的那一批）。
        upstream: tuple[str, ...] = ()
        if decision.kind is DecisionKind.REQUEST_EVIDENCE:
            synth = tasks.get(decision.task_id)
            upstream = synth.input_artifact_ids if synth else ()
        for planned in decision.tasks:
            task_id = prefix + planned.key
            if task_id in tasks:
                continue
            deps = tuple(prefix + d for d in planned.depends_on)
            inputs = upstream + tuple(f"art-{d}" for d in deps)
            profile = self._profile(planned)
            if self.skill_router is not None and planned.kind is TaskKind.SKILL:
                profile = self.skill_router(incident.incident_id, profile)
            stage = Stage.INITIAL_TASK_DISPATCH if round_no == 1 else Stage.DYNAMIC_EVIDENCE_COLLECTION
            task = self._new_task(incident.alert, incident.incident_id, task_id, planned.kind, stage, profile,
                                  planned.goal, capability=planned.capability, depends_on=deps, inputs=inputs)
            if self._create(task):
                report.created.append(task_id)

    def _unblock(self, tasks: dict[str, Task], report: AdvanceReport) -> None:
        for task in tasks.values():
            if task.status is not TaskStatus.BLOCKED:
                continue
            deps = [tasks.get(d) for d in task.depends_on]
            if any(d is None or d.status in FAILED_FINAL for d in deps):
                if self._takeover(task, TaskStatus.CANCELLED, error="依赖任务失败或被取消"):
                    report.cancelled.append(task.task_id)
            elif all(d.status in DONE for d in deps):
                if self._takeover(task, TaskStatus.READY):
                    self.queue.enqueue(task.task_id, task.priority, _ms(self.clock()))
                    report.unblocked.append(task.task_id)

    def _maybe_synthesize(self, incident: IncidentRecord, round_no: int, tasks: dict[str, Task],
                          decisions: list[CoordinatorDecision], report: AdvanceReport) -> None:
        prefix = f"{incident.incident_id}:r{round_no}:"
        round_tasks = [t for t in tasks.values() if t.task_id.startswith(prefix)]
        if not round_tasks or any(t.status not in SETTLED for t in round_tasks):
            return

        synth_id = f"{incident.incident_id}:synthesis:r{round_no}"
        synth = tasks.get(synth_id)
        if synth is None:
            runs = sum(1 for t in tasks.values() if t.kind in COORDINATOR_KINDS)
            if runs >= MAX_COORDINATOR_RUNS:
                self._escalate(incident, f"Coordinator 已运行 {runs} 次仍未收敛", tasks, report)
                return
            work = [t for t in tasks.values() if t.kind in (TaskKind.SKILL, TaskKind.EVIDENCE) and t.status in DONE]
            inputs = tuple(f"art-{t.task_id}" for t in sorted(work, key=lambda t: t.task_id))
            if not inputs:
                self._escalate(incident, "本轮所有取证任务均失败，没有可汇总的 Artifact", tasks, report)
                return
            task = self._new_task(incident.alert, incident.incident_id, synth_id, TaskKind.SYNTHESIS,
                                  Stage.COORDINATOR_SYNTHESIS, COORDINATOR,
                                  f"汇总第 {round_no} 轮证据：采纳、补证或升级", inputs=inputs,
                                  budget=COORDINATOR_SYNTHESIS_BUDGET)
            if self._create(task):
                report.created.append(synth_id)
        elif self._settled_without_decision(synth, decisions):
            self._escalate(incident, "汇总任务失败或未给出决策", tasks, report)

    # ------------------------------------------------------------ 终态

    def _conclude(self, incident: IncidentRecord, decision: CoordinatorDecision, tasks: dict[str, Task],
                  report: AdvanceReport) -> AdvanceReport:
        accepted_tasks = {
            a.task_id for aid in decision.accepted_artifact_ids
            if (a := self.store.get_artifact_by_id(aid)) is not None
        } | {t.task_id for t in tasks.values() if t.kind in COORDINATOR_KINDS}
        for task_id in sorted(accepted_tasks):
            task = tasks.get(task_id)
            if task is not None and task.status is TaskStatus.ARTIFACT_PUBLISHED:
                if self._takeover(task, TaskStatus.COMPLETED):
                    report.completed.append(task_id)
        self._cancel_open(tasks, report)
        concluded = self._set_status(incident, IncidentStatus.CONCLUDED, decision.rationale)
        report.status = IncidentStatus.CONCLUDED
        if concluded is not None and self.remediation_enabled:
            self._start_remediation(concluded, decision, report)
            report.status = self.store.get_incident(incident.incident_id).status
        return report

    def _escalate(self, incident: IncidentRecord, reason: str, tasks: dict[str, Task],
                  report: AdvanceReport) -> AdvanceReport:
        self._cancel_open(tasks, report)
        self.store.update_incident_status(incident.incident_id, IncidentStatus.ESCALATED,
                                          expected_version=incident.version, reason=reason)
        report.status = IncidentStatus.ESCALATED
        return report

    def _cancel_open(self, tasks: dict[str, Task], report: AdvanceReport) -> None:
        for task in tasks.values():
            if not task.is_terminal and task.status is not TaskStatus.ARTIFACT_PUBLISHED:
                if self._takeover(task, TaskStatus.CANCELLED, error="Incident 已收敛"):
                    report.cancelled.append(task.task_id)

    # ------------------------------------------------------------ 内部

    def _takeover(self, task: Task, to: TaskStatus, *, error: str | None = None) -> bool:
        """以新的 fencing token 接管任务并迁移状态；正在运行的 Worker 之后的写入会被拒绝。"""
        try:
            updated = task.transition(to, error=error)
            self.store.save_task(updated, fence=self.queue.next_fence(), takeover=True, expect=frozenset({task.status}))
            return True
        except StaleFence:
            return False  # 并发的 advance 已处理，或任务状态已变化

    def _create(self, task: Task) -> bool:
        created = self.store.create_task_if_absent(task)
        if created and task.status is TaskStatus.READY:
            self.queue.enqueue(task.task_id, task.priority, _ms(self.clock()))
        return created

    def _new_task(self, alert: AlertSnapshot, incident_id: str, task_id: str, kind: TaskKind, stage: Stage,
                  profile: AgentProfile, goal: str, *, capability=None, depends_on: tuple[str, ...] = (),
                  inputs: tuple[str, ...] = (), budget: TaskBudget | None = None) -> Task:
        budget = budget or profile.budget
        return Task(
            task_id=task_id, incident_id=incident_id, kind=kind, stage=stage, capability=capability,
            goal=goal[:300], priority=alert.priority,
            status=TaskStatus.BLOCKED if depends_on else TaskStatus.READY,
            skill_version=profile.skill_version, budget=budget,
            deadline_at=self.clock() + timedelta(seconds=budget.wall_clock_seconds),
            idempotency_key=task_id, depends_on=depends_on, input_artifact_ids=inputs,
        )


# 系统可以自行推进的状态；AWAITING_APPROVAL 要等人，CONCLUDED / RESOLVED / ESCALATED 是终态。
AUTO_STATUSES = frozenset({IncidentStatus.INVESTIGATING}) | (REMEDIATION_STATUSES - {IncidentStatus.AWAITING_APPROVAL})


def drive(orchestrator: IncidentOrchestrator, workers: list, incident_id: str, *, max_iterations: int = 50) -> int:
    """测试 / 回放用的同步驱动：轮流让 Worker 认领任务并推进 Incident，直到需要人工、收敛或没有进展。"""
    for iteration in range(1, max_iterations + 1):
        orchestrator.advance(incident_id)
        progressed = False
        for worker in workers:
            while worker.run_once() is not None:
                progressed = True
        report = orchestrator.advance(incident_id)
        if report.status not in AUTO_STATUSES:
            return iteration
        if not progressed and not report.created and not report.unblocked:
            return iteration
    return max_iterations
