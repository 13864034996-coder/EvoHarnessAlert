"""编排层持久化接口：任务状态、RunTrace、Checkpoint、Artifact。

所有写入都带 fencing token（租约令牌）：
- 认领任务时用 takeover=True，只有当新 token 大于库里的 token 才能写入，并把库里的 token 换成新值；
- 之后的每次写入都要求 token 与库里完全一致。
租约过期后，旧 Worker 手里的 token 已经小于新 Worker 的，它的任何写入都会抛 StaleFence，
因此“旧 Worker 卡住后又醒来”不会覆盖新 Worker 的结果。

MemoryRunStore 用于单元测试和离线回放；SqlRunStore（sql_store.py）用于生产，语义相同。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Iterable, Protocol, TypeVar, Union

from app.contracts.artifact import ArtifactV1
from app.contracts.decision import CoordinatorDecision
from app.contracts.observation import Observation
from app.contracts.remediation import ApprovalRecord, RemediationPlan, SafetyDecision
from app.contracts.replay import AlertSnapshot
from app.contracts.task import Task, TaskStatus


class StaleFence(RuntimeError):
    """写入方的 fencing token 已过期：租约已被他人接管。"""


class ArtifactConflict(RuntimeError):
    """同一 publish_key 已存在内容不同的 Artifact。"""


class IncidentStatus(str, Enum):
    """对应文档 8.7 的 Incident 状态（调查中 -> 安全审查 -> 人工审批 -> 执行 -> 恢复验证 -> 已解决）。"""

    INVESTIGATING = "INVESTIGATING"          # 诊断中
    CONCLUDED = "CONCLUDED"                  # 诊断已收敛；只读诊断模式下这是终态
    SAFETY_REVIEW = "SAFETY_REVIEW"          # 生成处置计划并做 Safety 审查
    AWAITING_APPROVAL = "AWAITING_APPROVAL"  # 等待人工审批
    EXECUTING = "EXECUTING"                  # 执行已授权的动作
    VERIFYING = "VERIFYING"                  # 恢复验证
    RESOLVED = "RESOLVED"                    # 恢复验证通过
    ESCALATED = "ESCALATED"                  # 升级人工


# Harness 通过 publish_decision 落库的结构化决策记录，按 RECORD_TYPE 区分。
DecisionRecord = Union[CoordinatorDecision, RemediationPlan, SafetyDecision]
RECORD_TYPES: dict[str, type] = {cls.RECORD_TYPE: cls for cls in (CoordinatorDecision, RemediationPlan, SafetyDecision)}
R = TypeVar("R", CoordinatorDecision, RemediationPlan, SafetyDecision)


@dataclass(frozen=True)
class IncidentRecord:
    incident_id: str
    tenant_id: str
    alert: AlertSnapshot
    status: IncidentStatus
    version: int  # 乐观锁版本号
    created_at: datetime
    status_reason: str | None = None


class TraceEventType(str, Enum):
    TASK_CLAIMED = "TASK_CLAIMED"
    MODEL_DECISION = "MODEL_DECISION"
    POLICY_DENIED = "POLICY_DENIED"
    TOOL_EXECUTED = "TOOL_EXECUTED"
    TOOL_REUSED = "TOOL_REUSED"            # 恢复后命中已落库的工具结果，不重复调用
    ARTIFACT_REJECTED = "ARTIFACT_REJECTED"
    ARTIFACT_PUBLISHED = "ARTIFACT_PUBLISHED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    ESCALATED = "ESCALATED"
    TASK_FAILED = "TASK_FAILED"
    LEASE_EXPIRED = "LEASE_EXPIRED"        # 由恢复任务写入
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    DEAD_LETTERED = "DEAD_LETTERED"
    DECISION_PUBLISHED = "DECISION_PUBLISHED"


TERMINAL_TRACE_EVENTS = frozenset({
    TraceEventType.ARTIFACT_PUBLISHED,
    TraceEventType.DECISION_PUBLISHED,
    TraceEventType.ESCALATED,
    TraceEventType.TASK_FAILED,
    TraceEventType.DEAD_LETTERED,
})


@dataclass(frozen=True)
class TraceEvent:
    seq: int  # 任务内从 1 开始连续递增
    at: datetime
    incident_id: str
    task_id: str
    attempt: int
    step: int
    event: TraceEventType
    payload: dict[str, Any]


class CheckpointEvent(str, Enum):
    """文档 0 章 Checkpoint Events。"""

    TASK_CLAIMED = "task_claimed"
    TOOL_CALL_COMPLETED = "tool_call_completed"
    MODEL_OUTPUT_VALIDATED = "model_output_validated"
    ARTIFACT_PUBLISHED = "artifact_published"
    # 失败 / 升级时落一次：保存已花掉的用量。否则重试会从更早的 Checkpoint 恢复用量，
    # 失败前那几次模型调用的 Token 就被“免单”，Incident 预算也会少算。
    TASK_FAILED = "task_failed"


@dataclass(frozen=True)
class Checkpoint:
    task: Task
    event: CheckpointEvent
    step: int
    context_version: str
    evidence_ids: tuple[str, ...]
    usage: dict[str, int]  # 跨尝试累计的预算用量
    at: datetime
    artifact_id: str | None = None
    # 工具完成时保存调用参数和结果，恢复时据此重建上下文、避免重复调用。
    tool: str | None = None
    tool_args: dict[str, Any] | None = None
    observation: Observation | None = None


class RunStore(Protocol):
    # Incident
    def create_incident(self, record: IncidentRecord) -> bool: ...
    def get_incident(self, incident_id: str) -> IncidentRecord: ...
    def update_incident_status(self, incident_id: str, status: IncidentStatus, *,
                               expected_version: int, reason: str | None = None) -> bool: ...
    # 任务
    def create_task(self, task: Task) -> None: ...
    def create_task_if_absent(self, task: Task) -> bool: ...
    def tasks_for_incident(self, incident_id: str) -> list[Task]: ...
    def get_task(self, task_id: str) -> Task: ...
    def tasks_with_status(self, statuses: Iterable[TaskStatus]) -> list[Task]: ...
    def save_task(self, task: Task, *, fence: int, takeover: bool = False,
                  expect: frozenset[TaskStatus] | None = None) -> None: ...
    def extend_lease(self, task_id: str, *, fence: int, lease_until: datetime) -> None: ...
    def append_trace(self, *, task: Task, fence: int, at: datetime, step: int,
                     event: TraceEventType, payload: dict[str, Any]) -> TraceEvent: ...
    def trace_for(self, task_id: str) -> tuple[TraceEvent, ...]: ...
    def save_checkpoint(self, checkpoint: Checkpoint, *, fence: int) -> None: ...
    def checkpoints(self, task_id: str) -> tuple[Checkpoint, ...]: ...
    def publish_artifact(self, artifact: ArtifactV1, task: Task, checkpoint: Checkpoint, *, fence: int) -> None: ...
    def get_artifact(self, publish_key: str) -> ArtifactV1 | None: ...
    def get_artifact_by_id(self, artifact_id: str) -> ArtifactV1 | None: ...
    def artifacts_for_incident(self, incident_id: str) -> list[ArtifactV1]: ...
    # Coordinator 决策
    def publish_decision(self, decision: DecisionRecord, report: ArtifactV1 | None, task: Task,
                         checkpoint: Checkpoint, *, fence: int) -> None: ...
    def save_decision(self, decision: DecisionRecord) -> bool: ...
    def decisions_for(self, incident_id: str) -> list[CoordinatorDecision]: ...
    def records_for(self, incident_id: str, record_type: type[R]) -> list[R]: ...
    # 人工审批
    def save_approval(self, approval: ApprovalRecord) -> bool: ...
    def approvals_for(self, incident_id: str) -> list[ApprovalRecord]: ...


@dataclass
class _TaskRow:
    task: Task
    fence: int = 0


@dataclass
class MemoryRunStore:
    """线程安全的内存实现，语义与 SqlRunStore 一致。"""

    _tasks: dict[str, _TaskRow] = field(default_factory=dict)
    _trace: list[TraceEvent] = field(default_factory=list)
    _checkpoints: list[Checkpoint] = field(default_factory=list)
    _artifacts: dict[str, ArtifactV1] = field(default_factory=dict)
    _incidents: dict[str, IncidentRecord] = field(default_factory=dict)
    _decisions: dict[str, DecisionRecord] = field(default_factory=dict)  # 按插入顺序
    _approvals: dict[str, ApprovalRecord] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    # ------------------------------------------------------------ Incident

    def create_incident(self, record):
        with self._lock:
            if record.incident_id in self._incidents:
                return False
            self._incidents[record.incident_id] = record
            return True

    def get_incident(self, incident_id):
        with self._lock:
            return self._incidents[incident_id]

    def update_incident_status(self, incident_id, status, *, expected_version, reason=None):
        from dataclasses import replace

        with self._lock:
            current = self._incidents[incident_id]
            if current.version != expected_version:
                return False
            self._incidents[incident_id] = replace(current, status=status, version=current.version + 1,
                                                   status_reason=reason)
            return True

    # ------------------------------------------------------------ 任务

    def create_task(self, task: Task) -> None:
        with self._lock:
            if task.task_id in self._tasks:
                raise ValueError(f"任务已存在: {task.task_id}")
            self._tasks[task.task_id] = _TaskRow(task)

    def create_task_if_absent(self, task: Task) -> bool:
        with self._lock:
            if task.task_id in self._tasks:
                return False
            self._tasks[task.task_id] = _TaskRow(task)
            return True

    def get_task(self, task_id: str) -> Task:
        with self._lock:
            return self._tasks[task_id].task

    def tasks_for_incident(self, incident_id: str) -> list[Task]:
        with self._lock:
            return [row.task for row in self._tasks.values() if row.task.incident_id == incident_id]

    def tasks_with_status(self, statuses: Iterable[TaskStatus]) -> list[Task]:
        wanted = set(statuses)
        with self._lock:
            return [row.task for row in self._tasks.values() if row.task.status in wanted]

    def fence_of(self, task_id: str) -> int:
        with self._lock:
            return self._tasks[task_id].fence

    def save_task(self, task, *, fence, takeover=False, expect=None):
        with self._lock:
            row = self._tasks[task.task_id]
            _check_fence(row.fence, fence, takeover)
            if expect is not None and row.task.status not in expect:
                raise StaleFence(f"{task.task_id} 当前状态 {row.task.status.value} 不在 {sorted(s.value for s in expect)}")
            row.task, row.fence = task, fence

    def extend_lease(self, task_id, *, fence, lease_until):
        with self._lock:
            row = self._tasks[task_id]
            _check_fence(row.fence, fence, False)
            row.task = row.task.model_copy(update={"lease_until": lease_until})

    def append_trace(self, *, task, fence, at, step, event, payload):
        with self._lock:
            self._assert_fence(task.task_id, fence)
            seq = sum(1 for e in self._trace if e.task_id == task.task_id) + 1
            record = TraceEvent(seq, at, task.incident_id, task.task_id, task.attempt, step, event, dict(payload))
            self._trace.append(record)
            return record

    def trace_for(self, task_id):
        with self._lock:
            return tuple(e for e in self._trace if e.task_id == task_id)

    @property
    def events(self) -> tuple[TraceEvent, ...]:
        with self._lock:
            return tuple(self._trace)

    def save_checkpoint(self, checkpoint, *, fence):
        with self._lock:
            self._assert_fence(checkpoint.task.task_id, fence)
            self._checkpoints.append(checkpoint)

    def checkpoints(self, task_id):
        with self._lock:
            return tuple(c for c in self._checkpoints if c.task.task_id == task_id)

    def publish_artifact(self, artifact, task, checkpoint, *, fence):
        # 三步在同一把锁内完成，对应 SQL 实现里的同一个事务。
        with self._lock:
            self._assert_fence(task.task_id, fence)
            existing = self._artifacts.get(artifact.publish_key)
            if existing is not None and existing != artifact:
                raise ArtifactConflict(artifact.publish_key)
            self._artifacts[artifact.publish_key] = artifact
            self.save_task(task, fence=fence)
            self._checkpoints.append(checkpoint)

    def get_artifact(self, publish_key):
        with self._lock:
            return self._artifacts.get(publish_key)

    def get_artifact_by_id(self, artifact_id):
        with self._lock:
            return next((a for a in self._artifacts.values() if a.artifact_id == artifact_id), None)

    def artifacts_for_incident(self, incident_id):
        with self._lock:
            return [a for a in self._artifacts.values() if a.incident_id == incident_id]

    def publish_decision(self, decision, report, task, checkpoint, *, fence):
        with self._lock:
            self._assert_fence(task.task_id, fence)
            existing = self._decisions.get(decision.decision_id)
            if existing is not None and existing != decision:
                raise ArtifactConflict(decision.decision_id)
            if report is not None:
                prior = self._artifacts.get(report.publish_key)
                if prior is not None and prior != report:
                    raise ArtifactConflict(report.publish_key)
                self._artifacts[report.publish_key] = report
            self._decisions[decision.decision_id] = decision
            self.save_task(task, fence=fence)
            self._checkpoints.append(checkpoint)

    def save_decision(self, decision):
        with self._lock:
            if decision.decision_id in self._decisions:
                return False
            self._decisions[decision.decision_id] = decision
            return True

    def decisions_for(self, incident_id):
        return self.records_for(incident_id, CoordinatorDecision)

    def records_for(self, incident_id, record_type):
        with self._lock:
            return [d for d in self._decisions.values()
                    if d.incident_id == incident_id and isinstance(d, record_type)]

    def save_approval(self, approval):
        with self._lock:
            existing = self._approvals.get(approval.approval_id)
            if existing is not None:
                if existing != approval:
                    raise ArtifactConflict(approval.approval_id)
                return False
            self._approvals[approval.approval_id] = approval
            return True

    def approvals_for(self, incident_id):
        with self._lock:
            return [a for a in self._approvals.values() if a.incident_id == incident_id]

    def _assert_fence(self, task_id: str, fence: int) -> None:
        row = self._tasks.get(task_id)
        if row is None or row.fence != fence:
            raise StaleFence(f"{task_id} fence {fence} 已失效")


def _check_fence(current: int, fence: int, takeover: bool) -> None:
    if takeover:
        if fence <= current:
            raise StaleFence(f"接管失败：fence {fence} 不大于当前 {current}")
    elif fence != current:
        raise StaleFence(f"fence {fence} 与当前 {current} 不一致")
