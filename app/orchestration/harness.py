"""Agent Execution Harness：单个任务的控制层。

职责：
- 状态：认领任务、推进状态机并持久化；每次写入都带 fencing token，Agent 不能改状态；
- 租约：每一步前续租；续租失败或写入被 fence 拒绝时立即停手，不再产生任何写入；
- 恢复：认领时读取该任务以往的 Checkpoint，恢复证据、观察结果和累计预算；
  已成功的工具调用（同工具同参数）直接复用，不再重复执行；
- 上下文：每一步给 Loop 构造只读 LoopContext，只含证据摘要；
- 预算：模型调用、工具调用、Token 跨尝试累计；墙钟时间按单次尝试计；
- 工具：白名单 + 注册表风险等级 + 预算，通过后才交给 Runtime；
- 质量：Artifact 身份字段由 Harness 注入；引用的证据必须真实观察到；一次格式修复机会；
- 留痕：每一步写 RunTrace，在固定边界保存 Checkpoint。

不在本类职责内：队列认领、失败后的重试/死信决策（Worker）、过期租约回收（RecoveryJob）。
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Protocol

from pydantic import ValidationError

from app.contracts.action import ActionProposal, ActionType
from app.contracts.artifact import ArtifactV1
from app.contracts.common import EvidenceKind
from app.contracts.decision import CoordinatorDecision, DecisionKind
from app.contracts.evidence import EvidenceRecord, EvidenceRef
from app.contracts.observation import Observation, ObservationStatus, RuntimeMeta
from app.contracts.replay import AlertSnapshot
from app.contracts.task import Task, TaskStatus
from app.orchestration.loop import AgentLoop, Decision, LoopContext, ModelCall, RemainingBudget
from app.orchestration.runtime import Runtime
from app.orchestration.store import (
    ArtifactConflict,
    Checkpoint,
    CheckpointEvent,
    MemoryRunStore,
    RunStore,
    StaleFence,
    TraceEventType,
)
from app.contracts.common import RiskLevel
from app.contracts.remediation import RemediationPlan, SafetyDecision
from app.orchestration.store import DecisionRecord
from app.orchestration.tools import (
    DECISION_ROLES,
    ROLE_COORDINATOR,
    ROLE_REMEDIATION,
    ROLE_SAFETY,
    TOOL_REGISTRY,
    AgentProfile,
    ToolSpec,
    risk_exceeds,
)

DECISION_SCHEMAS: dict[str, type] = {
    ROLE_COORDINATOR: CoordinatorDecision,
    ROLE_REMEDIATION: RemediationPlan,
    ROLE_SAFETY: SafetyDecision,
}

# 这些字段由 Harness 决定，模型的草稿里不允许出现，避免伪造身份或版本。
HARNESS_OWNED_FIELDS = frozenset({
    "schema_version", "artifact_id", "version", "incident_id", "task_id",
    "producer_agent", "producer_skill_version", "context_version",
})
HARNESS_OWNED_DECISION_FIELDS = frozenset({
    "schema_version", "decision_id", "incident_id", "task_id", "producer_agent", "report_artifact_id",
})

# 编排层提供的决策校验：不合规时抛 ValueError，信息会作为修复反馈交给 Agent。
DecisionValidator = Callable[[Any, tuple[ArtifactV1, ...]], None]
# 编排层提供的写操作授权：返回 None 表示放行，否则返回拒绝码。
ActionAuthorizer = Callable[[ActionProposal, "ToolSpec"], "str | None"]
GAP_REPORT_TYPE = "evidence_gap_report"


class OutcomeStatus(str, Enum):
    PUBLISHED = "PUBLISHED"          # 正常发布 Artifact
    GAP_REPORTED = "GAP_REPORTED"    # 证据不足或预算耗尽，发布缺口报告
    ESCALATED = "ESCALATED"          # Agent 请求人工，任务进入死信
    FAILED = "FAILED"                # Loop 异常或 Artifact 两次校验失败
    LEASE_LOST = "LEASE_LOST"        # 租约被接管，本 Worker 已停手，结果以新持有者为准


# 可以由 Worker 自动重试的失败；其余失败重试也不会变好，直接进死信。
RETRYABLE_FAILURES = frozenset({"LOOP_ERROR"})


@dataclass
class Usage:
    model_calls: int = 0
    repair_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class TaskOutcome:
    status: OutcomeStatus
    task: Task
    artifact: ArtifactV1 | None
    reason: str | None
    evidence: dict[str, EvidenceRecord]
    usage: Usage
    failure_code: str | None = None
    resumed: bool = False
    executed_tools: list[str] = field(default_factory=list)
    decision: CoordinatorDecision | None = None

    @property
    def retryable(self) -> bool:
        return self.status is OutcomeStatus.FAILED and self.failure_code in RETRYABLE_FAILURES


@dataclass(frozen=True)
class Claim:
    worker_id: str
    fence: int
    lease_until: datetime


class LeaseGuard(Protocol):
    def renew(self) -> bool:
        """续租；返回 False 表示租约已丢失。"""
        ...


class _AlwaysHeld:
    def renew(self) -> bool:
        return True


class ArtifactRejected(ValueError):
    pass


class _LeaseLost(Exception):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AgentHarness:
    def __init__(
        self,
        runtime: Runtime,
        *,
        store: RunStore | None = None,
        clock: Callable[[], datetime] = _utcnow,
        worker_id: str = "harness-local",
        lease_seconds: int = 90,
        heartbeat_seconds: int = 30,
        max_format_repairs: int = 1,
    ):
        self.runtime = runtime
        self.store = store if store is not None else MemoryRunStore()
        self.clock = clock
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.max_format_repairs = max_format_repairs

    def run_task(self, task: Task, alert: AlertSnapshot, profile: AgentProfile, loop: AgentLoop, *,
                 claim: Claim | None = None, lease: LeaseGuard | None = None,
                 decision_validator: DecisionValidator | None = None,
                 action_authorizer: ActionAuthorizer | None = None) -> TaskOutcome:
        if claim is None:
            # 本地直接执行（离线回放）：用纳秒时间戳当 fencing token，单调递增即可。
            claim = Claim(self.worker_id, time.time_ns(), self.clock() + timedelta(seconds=self.lease_seconds))
        return _TaskRun(self, task, alert, profile, loop, claim, lease or _AlwaysHeld(),
                        decision_validator, action_authorizer).run()


class _TaskRun:
    """一次任务执行的可变状态，只在 run_task 内部使用。"""

    def __init__(self, harness: AgentHarness, task: Task, alert: AlertSnapshot, profile: AgentProfile,
                 loop: AgentLoop, claim: Claim, lease: LeaseGuard, decision_validator: DecisionValidator | None,
                 action_authorizer: ActionAuthorizer | None = None):
        if task.status is not TaskStatus.READY:
            raise ValueError(f"只能执行 READY 状态的任务，当前为 {task.status.value}")
        if task.skill_version != profile.skill_version:
            raise ValueError(f"任务要求 {task.skill_version}，Agent 提供 {profile.skill_version}")
        self.decision_validator = decision_validator
        self.action_authorizer = action_authorizer
        self.inputs: tuple[ArtifactV1, ...] = ()
        self.records: tuple = ()
        self.normalized_fields: list[str] = []
        # 上游 Artifact 里登记过的证据：汇总报告可以引用，但类型必须一致。
        self.inherited: dict[str, EvidenceKind] = {}
        self.h = harness
        self.store = harness.store
        self.task = task
        self.alert = alert
        self.profile = profile
        self.loop = loop
        self.claim = claim
        self.lease = lease
        self.usage = Usage()
        self.evidence: dict[str, EvidenceRecord] = {}
        self.observations: list[Observation] = []
        self.executed_tools: list[str] = []
        self.reuse_cache: dict[str, Observation] = {}
        self.step = 0
        # 上一次模型调用的输入 Token：同一任务内上下文只增不减，用它估算下一次调用的最低输入量。
        self.last_input_tokens = 0
        self.resumed = False
        self.started_at = harness.clock()
        self.last_db_heartbeat = self.started_at

    # ------------------------------------------------------------ 主流程

    def run(self) -> TaskOutcome:
        try:
            return self._run()
        except (_LeaseLost, StaleFence) as exc:
            # 租约已被他人接管：不再写任何东西，交给新持有者。
            return self._outcome(OutcomeStatus.LEASE_LOST, None, f"LEASE_LOST: {exc}", "LEASE_LOST")

    def _run(self) -> TaskOutcome:
        claimed = self.task.transition(TaskStatus.CLAIMED, worker_id=self.claim.worker_id, lease_until=self.claim.lease_until)
        self._set_task(claimed, takeover=True, expect=frozenset({TaskStatus.READY}))
        restored = self._restore()
        self._trace(TraceEventType.TASK_CLAIMED, worker_id=self.claim.worker_id, fence=self.claim.fence,
                    attempt=self.task.attempt, resumed=self.resumed, restored_observations=restored)
        self._checkpoint(CheckpointEvent.TASK_CLAIMED)
        self._set_task(self.task.transition(TaskStatus.RUNNING, worker_id=self.claim.worker_id))
        missing = self._load_inputs()
        if missing:
            return self._fail("INPUT_MISSING", f"上游 Artifact 不存在: {missing}")

        feedback: str | None = None
        repairs_left = self.h.max_format_repairs
        repair_mode = False

        while True:
            self.step += 1
            self._heartbeat()
            if not repair_mode:
                stop = self._budget_stop_reason()
                if stop:
                    return self._finish_with_gaps(stop, [stop], budget=True)
            # 修复调用同样要检查：剩余额度装不下一次完整上下文时，调用必然超预算，不如不发。
            projected = self._projected_token_stop()
            if projected:
                return self._finish_with_gaps("BUDGET_EXHAUSTED: tokens", [projected], budget=True)

            ctx = self._context(feedback, repair_mode)
            try:
                decision = self.loop.decide(ctx)
            except Exception as exc:  # 模型 API 错误、JSON 解析失败等都会落到这里
                calls = getattr(exc, "calls", ())
                if calls:
                    # 格式修复后仍失败：两次调用的 Token 已经花掉，照样计入预算并留痕。
                    self._account_usage(calls, repair_mode, actions=[])
                return self._fail("LOOP_ERROR", f"{type(exc).__name__}: {exc}"[:300])

            self._heartbeat()
            self._account(decision, repair_mode)
            if self._tokens_exceeded():
                return self._finish_with_gaps("BUDGET_EXHAUSTED: tokens", ["Token 预算耗尽"], budget=True)

            terminal = decision.terminal
            if repair_mode and terminal is None:
                return self._fail("ARTIFACT_INVALID", "格式修复阶段不允许新增工具调用")

            if terminal is None:
                for action in decision.actions:
                    self._heartbeat()
                    self._run_tool(action)
                continue

            if terminal.type is ActionType.NEED_MORE_EVIDENCE:
                return self._finish_with_gaps("NEED_MORE_EVIDENCE", list(terminal.gaps))
            if terminal.type is ActionType.ESCALATE_TO_HUMAN:
                return self._escalate(terminal)

            try:
                if terminal.type is ActionType.PUBLISH_DECISION:
                    decision, report = self._build_decision(terminal)
                    return self._publish_decision(decision, report)
                if self.profile.role in DECISION_ROLES:
                    raise ArtifactRejected(f"{self.profile.name} 只能发布决策（publish_decision），不能直接发布 Artifact")
                artifact = self._build_artifact(terminal.artifact_draft or {})
            except ArtifactRejected as exc:
                # 被拒绝的草稿截断后留痕：审计时能看到模型到底提交了什么。
                draft = terminal.decision_draft if terminal.type is ActionType.PUBLISH_DECISION else terminal.artifact_draft
                self._trace(TraceEventType.ARTIFACT_REJECTED, reason=str(exc), repairs_left=repairs_left,
                            draft_excerpt=json.dumps(draft, ensure_ascii=False, default=str)[:2000])
                if repairs_left <= 0:
                    return self._fail("ARTIFACT_INVALID", str(exc))
                repairs_left -= 1
                feedback, repair_mode = str(exc), True
                continue
            return self._publish(artifact, OutcomeStatus.PUBLISHED, None)

    # ------------------------------------------------------------ 恢复与租约

    def _load_inputs(self) -> list[str]:
        loaded, missing = [], []
        for artifact_id in self.task.input_artifact_ids:
            artifact = self.store.get_artifact_by_id(artifact_id)
            if artifact is None or artifact.incident_id != self.task.incident_id:
                missing.append(artifact_id)  # 跨 Incident 的 Artifact 也视为不存在
            else:
                loaded.append(artifact)
        self.inputs = tuple(loaded)
        self.inherited = {ref.evidence_id: ref.kind for a in self.inputs for ref in a.evidence_refs}
        if self.profile.role in DECISION_ROLES:
            self.records = tuple(
                record for cls in DECISION_SCHEMAS.values()
                for record in self.store.records_for(self.task.incident_id, cls)
            )
        return missing

    def _restore(self) -> int:
        """从以往尝试的 Checkpoint 恢复证据、观察结果和累计预算；返回恢复的观察条数。"""
        history = [c for c in self.store.checkpoints(self.task.task_id) if c.task.attempt < self.task.attempt]
        if not history:
            return 0
        self.resumed = True
        latest = history[-1]
        self.usage = Usage(**latest.usage)
        self.step = latest.step
        restored = 0
        for cp in history:
            if cp.event is not CheckpointEvent.TOOL_CALL_COMPLETED or cp.observation is None:
                continue
            obs = cp.observation
            self.observations.append(obs)
            self.executed_tools.append(obs.tool)
            for record in obs.evidence:
                self.evidence[record.evidence_id] = record
            if obs.status is ObservationStatus.SUCCESS and cp.tool is not None:
                self.reuse_cache[_call_key(cp.tool, cp.tool_args or {})] = obs
            restored += 1
        return restored

    def _heartbeat(self) -> None:
        if not self.lease.renew():
            raise _LeaseLost("续租失败")
        now = self.h.clock()
        if (now - self.last_db_heartbeat).total_seconds() >= self.h.heartbeat_seconds:
            # MySQL 里的 lease_until 也要往后推，RecoveryJob 才不会把活着的 Worker 当成掉线。
            until = now + timedelta(seconds=self.h.lease_seconds)
            self.store.extend_lease(self.task.task_id, fence=self.claim.fence, lease_until=until)
            self.task = self.task.model_copy(update={"lease_until": until})
            self.last_db_heartbeat = now

    def _set_task(self, task: Task, *, takeover: bool = False, expect: frozenset[TaskStatus] | None = None) -> None:
        self.store.save_task(task, fence=self.claim.fence, takeover=takeover, expect=expect)
        self.task = task

    # ------------------------------------------------------------ 预算

    def _budget_stop_reason(self) -> str | None:
        budget = self.task.budget
        if self.usage.model_calls >= budget.model_calls:
            return "BUDGET_EXHAUSTED: model_calls"
        if (self.h.clock() - self.started_at).total_seconds() > budget.wall_clock_seconds:
            return "BUDGET_EXHAUSTED: wall_clock"
        return None

    def _projected_token_stop(self) -> str | None:
        """调用前预判：剩余输入额度小于上一次调用的输入量时，返回停止原因。"""
        if self.last_input_tokens <= 0:
            return None  # 首次调用或从 Checkpoint 恢复后还没有参照值
        remaining = self.task.budget.input_tokens - self.usage.input_tokens
        if remaining < self.last_input_tokens:
            return (f"Token 预算不足以再调用一次模型：剩余输入 {max(remaining, 0)}，"
                    f"上一次调用输入 {self.last_input_tokens}")
        return None

    def _tokens_exceeded(self) -> bool:
        budget = self.task.budget
        return self.usage.input_tokens > budget.input_tokens or self.usage.output_tokens > budget.output_tokens

    def _account(self, decision: Decision, repair_mode: bool) -> None:
        # ScriptedLoop 不提供逐次明细，按一次调用记
        calls = decision.calls or (ModelCall(input_tokens=decision.input_tokens, output_tokens=decision.output_tokens),)
        self._account_usage(calls, repair_mode,
                            actions=[{"type": a.type.value, "tool": a.tool} for a in decision.actions],
                            detailed=bool(decision.calls))

    def _account_usage(self, calls: tuple[ModelCall, ...], repair_mode: bool, *, actions: list[dict[str, Any]],
                       detailed: bool = True) -> None:
        if repair_mode:
            self.usage.repair_calls += 1  # 格式修复不占模型调用预算，但 Token 照算
        else:
            self.usage.model_calls += 1
        input_tokens = sum(c.input_tokens for c in calls)
        output_tokens = sum(c.output_tokens for c in calls)
        self.usage.input_tokens += input_tokens
        self.usage.output_tokens += output_tokens
        # 预判下一次调用的输入量要用单次调用的值；格式修复那次会多带上一份回复，取第一次更接近真实上下文。
        self.last_input_tokens = calls[0].input_tokens
        payload: dict[str, Any] = dict(
            repair=repair_mode,
            actions=actions,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        if detailed:
            payload.update(
                http_calls=len(calls),
                format_repairs=sum(1 for c in calls if c.format_repair),
                calls=[c.model_dump(mode="json", exclude_none=True) for c in calls],
            )
        self._trace(TraceEventType.MODEL_DECISION, **payload)

    def _remaining(self) -> RemainingBudget:
        b = self.task.budget
        return RemainingBudget(
            model_calls=max(b.model_calls - self.usage.model_calls, 0),
            tool_calls=max(b.tool_calls - self.usage.tool_calls, 0),
            input_tokens=max(b.input_tokens - self.usage.input_tokens, 0),
            output_tokens=max(b.output_tokens - self.usage.output_tokens, 0),
        )

    # ------------------------------------------------------------ 工具

    def _run_tool(self, action: ActionProposal) -> None:
        tool = action.tool or ""
        spec = TOOL_REGISTRY.get(tool)
        denial: tuple[ObservationStatus, str] | None = None
        if tool not in self.profile.allowed_tools:
            denial = (ObservationStatus.DENIED, "NOT_ALLOWLISTED")
        elif spec is None:
            denial = (ObservationStatus.DENIED, "UNKNOWN_TOOL")
        elif risk_exceeds(spec.risk_level, self.profile.max_risk):
            denial = (ObservationStatus.DENIED, "RISK_TOO_HIGH")
        elif spec.risk_level is not RiskLevel.R0:
            # 有副作用的工具：必须带幂等键，并由编排层按 Safety 审查和人工审批逐次授权。
            if not action.idempotency_key:
                denial = (ObservationStatus.DENIED, "MISSING_IDEMPOTENCY_KEY")
            elif self.action_authorizer is None:
                denial = (ObservationStatus.DENIED, "WRITE_NOT_AUTHORIZED")
            else:
                code = self.action_authorizer(action, spec)
                if code is not None:
                    denial = (ObservationStatus.DENIED, code)

        if denial is None:
            cached = self.reuse_cache.get(_call_key(tool, action.args))
            if cached is not None:
                # 同工具同参数已经成功过：直接复用，不占工具预算，也不打扰外部系统。
                self.observations.append(cached)
                self._trace(TraceEventType.TOOL_REUSED, tool=tool, args=action.args,
                            evidence_ids=[e.evidence_id for e in cached.evidence])
                return
            if self.usage.tool_calls >= self.task.budget.tool_calls:
                denial = (ObservationStatus.BUDGET_EXCEEDED, "TOOL_BUDGET_EXHAUSTED")

        if denial:
            status, code = denial
            obs = Observation(
                tool=tool, status=status, summary=f"Harness 拒绝执行 {tool}: {code}",
                error_code=code, runtime_meta=RuntimeMeta(duration_ms=0),
            )
            self.observations.append(obs)
            self._trace(
                TraceEventType.POLICY_DENIED, tool=tool, code=code,
                declared_risk=action.risk_level.value,
                registry_risk=spec.risk_level.value if spec else None,
            )
            return

        self.usage.tool_calls += 1
        obs = self._safe_execute(tool, action.args)
        self.observations.append(obs)
        self.executed_tools.append(tool)
        if obs.status is ObservationStatus.SUCCESS:
            self.reuse_cache[_call_key(tool, action.args)] = obs
        self._trace(
            TraceEventType.TOOL_EXECUTED,
            tool=tool,
            args=action.args,
            status=obs.status.value,
            error_code=obs.error_code,
            evidence_ids=[e.evidence_id for e in obs.evidence],
            duration_ms=obs.runtime_meta.duration_ms,
        )
        self._checkpoint(CheckpointEvent.TOOL_CALL_COMPLETED, tool=tool, tool_args=action.args, observation=obs)

    def _safe_execute(self, tool: str, args: dict[str, Any]) -> Observation:
        try:
            obs = self.h.runtime.execute(tool, args)
        except Exception as exc:
            return _invalid(tool, "RUNTIME_EXCEPTION", f"{type(exc).__name__}: {exc}")
        if not isinstance(obs, Observation) or obs.tool != tool:
            return _invalid(tool, "INVALID_OBSERVATION", "Runtime 返回的 Observation 与请求不匹配")
        for record in obs.evidence:
            existing = self.evidence.get(record.evidence_id)
            if existing is not None and existing != record:
                return _invalid(tool, "EVIDENCE_ID_CONFLICT", f"{record.evidence_id} 与已有证据内容不同")
        for record in obs.evidence:
            self.evidence[record.evidence_id] = record
        return obs

    # ------------------------------------------------------------ Artifact

    def _identity(self) -> dict[str, Any]:
        return {
            "artifact_id": f"art-{self.task.task_id}",
            "version": 1,
            "incident_id": self.task.incident_id,
            "task_id": self.task.task_id,
            "producer_agent": self.profile.name,
            "producer_skill_version": self.profile.skill_version,
            "context_version": self._context_version(),
        }

    def _context_version(self) -> str:
        # 证据集合变化就换版本号，回放时能知道模型当时看到的是哪一版上下文。
        return f"ctx_{self.task.task_id}_e{len(self.evidence)}"

    def _build_artifact(self, draft: dict[str, Any]) -> ArtifactV1:
        owned = sorted(HARNESS_OWNED_FIELDS & draft.keys())
        if owned:
            raise ArtifactRejected(f"草稿不能包含 Harness 管理的字段: {owned}")
        draft, fixed = normalize_draft(draft)
        self.normalized_fields.extend(fixed)
        try:
            artifact = ArtifactV1.model_validate({**draft, **self._identity()})
        except ValidationError as exc:
            messages = format_validation_errors(exc)
            raise ArtifactRejected(f"Schema 校验失败: {messages}") from None

        for ref in artifact.evidence_refs:
            observed = self.evidence.get(ref.evidence_id)
            actual = observed.kind if observed is not None else self.inherited.get(ref.evidence_id)
            if actual is None:
                raise ArtifactRejected(f"引用了本任务未观察到、上游也未登记的证据: {ref.evidence_id}")
            if actual is not ref.kind:
                raise ArtifactRejected(f"证据类型不一致: {ref.evidence_id} 声明 {ref.kind.value}，实际 {actual.value}")
        self._checkpoint(CheckpointEvent.MODEL_OUTPUT_VALIDATED)
        return artifact

    def _build_decision(self, action: ActionProposal) -> tuple[DecisionRecord, ArtifactV1 | None]:
        schema = DECISION_SCHEMAS.get(self.profile.role)
        if schema is None:
            raise ArtifactRejected("只有 Coordinator / Remediation / Safety 可以发布决策")
        draft = action.decision_draft or {}
        owned = sorted(HARNESS_OWNED_DECISION_FIELDS & draft.keys())
        if owned:
            raise ArtifactRejected(f"决策草稿不能包含 Harness 管理的字段: {owned}")

        is_coordinator = schema is CoordinatorDecision
        report = None
        if action.artifact_draft is not None:
            if not is_coordinator or draft.get("kind") != DecisionKind.CONCLUDE.value:
                raise ArtifactRejected("只有 Coordinator 的 CONCLUDE 决策可以附带报告")
            report = self._build_artifact(action.artifact_draft)
        identity = {
            "decision_id": f"dec-{self.task.task_id}",
            "incident_id": self.task.incident_id,
            "task_id": self.task.task_id,
            "producer_agent": self.profile.name,
        }
        if is_coordinator:
            identity["report_artifact_id"] = report.artifact_id if report else None
        try:
            decision = schema.model_validate({**draft, **identity})
        except ValidationError as exc:
            messages = format_validation_errors(exc)
            raise ArtifactRejected(f"决策 Schema 校验失败: {messages}") from None

        if is_coordinator:
            if decision.kind is DecisionKind.CONCLUDE and report is None:
                raise ArtifactRejected(
                    "CONCLUDE 决策缺少最终报告：同一个 publish_decision 动作里必须同时提供 decision_draft 和 "
                    "artifact_draft（artifact_type=root_cause_report，按 Artifact 草稿格式填写），"
                    "当前只提供了 decision_draft")
            input_ids = {a.artifact_id for a in self.inputs}
            unknown = sorted((set(decision.accepted_artifact_ids) | set(decision.rejected_artifact_ids)) - input_ids)
            if unknown:
                raise ArtifactRejected(f"决策引用了不在输入中的 Artifact: {unknown}")
        if self.decision_validator is not None:
            try:
                self.decision_validator(decision, self.inputs)
            except ValueError as exc:
                raise ArtifactRejected(f"决策不符合编排规则: {exc}") from None
        return decision, report

    def _publish_decision(self, decision: DecisionRecord, report: ArtifactV1 | None) -> TaskOutcome:
        published = self.task.transition(TaskStatus.ARTIFACT_PUBLISHED)
        checkpoint = self._make_checkpoint(CheckpointEvent.ARTIFACT_PUBLISHED, task=published,
                                           artifact_id=report.artifact_id if report else None)
        try:
            self.store.publish_decision(decision, report, published, checkpoint, fence=self.claim.fence)
        except ArtifactConflict as exc:
            return self._fail("ARTIFACT_CONFLICT", str(exc))
        self.task = published
        payload: dict[str, Any] = {"decision_id": decision.decision_id, "record_type": decision.RECORD_TYPE}
        if isinstance(decision, CoordinatorDecision):
            payload.update(kind=decision.kind.value, tasks=[t.key for t in decision.tasks],
                           accepted=list(decision.accepted_artifact_ids), report_artifact_id=decision.report_artifact_id)
        elif isinstance(decision, RemediationPlan):
            payload.update(actions=[{"action_id": a.action_id, "tool": a.tool} for a in decision.actions])
        else:
            payload.update(verdicts={r.action_id: r.verdict.value for r in decision.reviews})
        self._trace(TraceEventType.DECISION_PUBLISHED, **payload)
        outcome = self._outcome(OutcomeStatus.PUBLISHED, report, None)
        outcome.decision = decision
        return outcome

    def _finish_with_gaps(self, reason: str, gaps: list[str], *, budget: bool = False) -> TaskOutcome:
        """证据不足或预算耗尽：Harness 发布只含缺口的报告，不编造事实。"""
        if budget:
            self._trace(TraceEventType.BUDGET_EXHAUSTED, reason=reason, usage=asdict(self.usage))
        artifact = ArtifactV1.model_validate({
            **self._identity(),
            "artifact_type": GAP_REPORT_TYPE,
            "evidence_refs": [EvidenceRef(evidence_id=r.evidence_id, kind=r.kind) for r in self.evidence.values()],
            "confidence": 0.0,
            "gaps": gaps or [reason],
        })
        return self._publish(artifact, OutcomeStatus.GAP_REPORTED, reason)

    def _publish(self, artifact: ArtifactV1, status: OutcomeStatus, reason: str | None) -> TaskOutcome:
        published = self.task.transition(TaskStatus.ARTIFACT_PUBLISHED)
        checkpoint = self._make_checkpoint(CheckpointEvent.ARTIFACT_PUBLISHED, task=published, artifact_id=artifact.artifact_id)
        try:
            # Artifact、任务状态、Checkpoint 原子写入，不会出现“发布了但任务还在跑”的中间态。
            self.store.publish_artifact(artifact, published, checkpoint, fence=self.claim.fence)
        except ArtifactConflict as exc:
            return self._fail("ARTIFACT_CONFLICT", str(exc))
        self.task = published
        self._trace(
            TraceEventType.ARTIFACT_PUBLISHED,
            artifact_id=artifact.artifact_id,
            artifact_type=artifact.artifact_type,
            publish_key=artifact.publish_key,
            evidence_ids=[r.evidence_id for r in artifact.evidence_refs],
            normalized_fields=sorted(set(self.normalized_fields)),
        )
        return self._outcome(status, artifact, reason)

    # ------------------------------------------------------------ 失败与升级

    def _fail(self, code: str, detail: str) -> TaskOutcome:
        self._set_task(self.task.transition(TaskStatus.FAILED, error=f"{code}: {detail}"))
        self._checkpoint(CheckpointEvent.TASK_FAILED)
        self._trace(TraceEventType.TASK_FAILED, code=code, detail=detail, retryable=code in RETRYABLE_FAILURES)
        return self._outcome(OutcomeStatus.FAILED, None, f"{code}: {detail}", code)

    def _escalate(self, action: ActionProposal) -> TaskOutcome:
        reason = f"ESCALATED_TO_HUMAN: {action.reason}"
        self._set_task(self.task.transition(TaskStatus.FAILED, error=reason))
        self._checkpoint(CheckpointEvent.TASK_FAILED)
        # 人工升级不应被队列自动重试，直接进入死信（文档：死信即人工处理队列）。
        self._set_task(self.task.transition(TaskStatus.DEAD_LETTER, error=reason))
        self._trace(TraceEventType.ESCALATED, reason=action.reason, gaps=list(action.gaps))
        return self._outcome(OutcomeStatus.ESCALATED, None, reason, "ESCALATED_TO_HUMAN")

    # ------------------------------------------------------------ 辅助

    def _context(self, feedback: str | None, repair_mode: bool) -> LoopContext:
        return LoopContext(
            task=self.task,
            alert=self.alert,
            step=self.step,
            observations=tuple(self.observations),
            evidence=tuple(self.evidence.values()),
            remaining=self._remaining(),
            input_artifacts=self.inputs,
            incident_records=self.records,
            feedback=feedback,
            repair_mode=repair_mode,
        )

    def _trace(self, event: TraceEventType, **payload: Any) -> None:
        self.store.append_trace(task=self.task, fence=self.claim.fence, at=self.h.clock(),
                                step=self.step, event=event, payload=payload)

    def _make_checkpoint(self, event: CheckpointEvent, *, task: Task | None = None, artifact_id: str | None = None,
                         tool: str | None = None, tool_args: dict[str, Any] | None = None,
                         observation: Observation | None = None) -> Checkpoint:
        return Checkpoint(
            task=task or self.task,
            event=event,
            step=self.step,
            context_version=self._context_version(),
            evidence_ids=tuple(self.evidence),
            usage=asdict(self.usage),
            at=self.h.clock(),
            artifact_id=artifact_id,
            tool=tool,
            tool_args=dict(tool_args) if tool_args is not None else None,
            observation=observation,
        )

    def _checkpoint(self, event: CheckpointEvent, **kwargs: Any) -> None:
        self.store.save_checkpoint(self._make_checkpoint(event, **kwargs), fence=self.claim.fence)

    def _outcome(self, status: OutcomeStatus, artifact: ArtifactV1 | None, reason: str | None,
                 failure_code: str | None = None) -> TaskOutcome:
        return TaskOutcome(
            status=status,
            task=self.task,
            artifact=artifact,
            reason=reason,
            evidence=dict(self.evidence),
            usage=self.usage,
            failure_code=failure_code,
            resumed=self.resumed,
            executed_tools=list(self.executed_tools),
        )


# 只接受“字符串数组”的字段：模型常把单个元素写成字符串，这里只做格式包装，不改变语义。
_LIST_FIELDS = {
    "facts": ("evidence_ids",),
    "hypotheses": ("supporting_evidence", "counter_evidence"),
    "next_task_proposals": ("evidence_ids",),
}


def normalize_draft(draft: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """应为字符串数组、却给了单个字符串的字段，包装成 [字符串]。

    只处理这一种纯格式问题；类型、引用、证据一致性等实质校验仍由 ArtifactV1 严格执行。
    返回归一化后的草稿和被修正的字段路径（写入轨迹，方便审计）。
    """
    fixed: list[str] = []
    out = dict(draft)
    if isinstance(out.get("gaps"), str):
        out["gaps"] = [out["gaps"]]
        fixed.append("gaps")
    for section, keys in _LIST_FIELDS.items():
        items = out.get(section)
        if not isinstance(items, list):
            continue
        normalized = []
        for i, item in enumerate(items):
            if isinstance(item, dict):
                item = dict(item)
                for key in keys:
                    if isinstance(item.get(key), str):
                        item[key] = [item[key]]
                        fixed.append(f"{section}.{i}.{key}")
            normalized.append(item)
        out[section] = normalized
    return out, fixed


def format_validation_errors(exc: ValidationError, limit: int = 6) -> str:
    """把 Pydantic 错误整理成“字段路径: 原因（实际值）”，让模型修复时知道具体改哪里。"""
    parts = []
    for err in exc.errors()[:limit]:
        loc = ".".join(str(x) for x in err["loc"]) or "<根>"
        value = json.dumps(err.get("input"), ensure_ascii=False, default=str)
        value = value if len(value) <= 80 else value[:77] + "..."
        parts.append(f"{loc}: {err['msg']}（实际值：{value}）")
    extra = len(exc.errors()) - limit
    return "; ".join(parts) + (f"; 另有 {extra} 处错误" if extra > 0 else "")


def _call_key(tool: str, args: dict[str, Any]) -> str:
    return tool + ":" + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


def _invalid(tool: str, code: str, summary: str) -> Observation:
    return Observation(
        tool=tool, status=ObservationStatus.INVALID_DATA, summary=summary[:1000],
        error_code=code, runtime_meta=RuntimeMeta(duration_ms=0),
    )
