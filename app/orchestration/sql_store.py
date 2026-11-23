"""RunStore 的 SQLAlchemy 实现（生产用 MySQL，单元测试可用 SQLite）。

表名统一加 orch_ 前缀，与旧链路的 incidents / agent_run_traces 等表分开，
新旧链路可以并存，等新链路接入 API 后再合并。

并发控制：
- 任务行的 fence 列是唯一的写入凭证，所有写入都用“条件 UPDATE + 检查匹配行数”实现；
- 追加 Trace / Checkpoint / 发布 Artifact 时先 SELECT ... FOR UPDATE 锁住任务行，
  既校验 fence，也让同一任务的 seq 分配串行化；
- 发布 Artifact、推进任务状态、写 Checkpoint 在同一个事务里完成。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, UniqueConstraint, func, select, update
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.contracts.artifact import ArtifactV1
from app.contracts.decision import CoordinatorDecision
from app.contracts.observation import Observation
from app.contracts.remediation import ApprovalRecord
from app.contracts.replay import AlertSnapshot
from app.contracts.task import Task, TaskStatus
from app.orchestration.store import (
    ArtifactConflict,
    Checkpoint,
    CheckpointEvent,
    DecisionRecord,
    IncidentRecord,
    IncidentStatus,
    StaleFence,
    TraceEvent,
    TraceEventType,
)

_ID = BigInteger().with_variant(Integer, "sqlite")  # SQLite 只有 INTEGER 主键才自增
_JSON_TEXT = Text().with_variant(MEDIUMTEXT(), "mysql")  # MySQL TEXT 只有 64KB


class OrchestrationBase(DeclarativeBase):
    pass


class IncidentRow(OrchestrationBase):
    __tablename__ = "orch_incidents"

    incident_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    priority: Mapped[str] = mapped_column(String(4), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    status_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    alert: Mapped[str] = mapped_column(_JSON_TEXT)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class DecisionRow(OrchestrationBase):
    __tablename__ = "orch_decisions"

    id: Mapped[int] = mapped_column(_ID, primary_key=True, autoincrement=True)  # 决策顺序
    decision_id: Mapped[str] = mapped_column(String(160), unique=True)
    incident_id: Mapped[str] = mapped_column(String(128), index=True)
    task_id: Mapped[str] = mapped_column(String(128), index=True)
    record_type: Mapped[str] = mapped_column(String(32), index=True)  # coordinator / remediation_plan / safety_review
    kind: Mapped[str] = mapped_column(String(32))
    content: Mapped[str] = mapped_column(_JSON_TEXT)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class ApprovalRow(OrchestrationBase):
    __tablename__ = "orch_approvals"

    approval_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    incident_id: Mapped[str] = mapped_column(String(128), index=True)
    action_id: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    approver_id: Mapped[str] = mapped_column(String(128))
    content: Mapped[str] = mapped_column(_JSON_TEXT)
    decided_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class TaskRow(OrchestrationBase):
    __tablename__ = "orch_tasks"

    task_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    incident_id: Mapped[str] = mapped_column(String(128), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True)
    priority: Mapped[str] = mapped_column(String(4), index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    fence: Mapped[int] = mapped_column(BigInteger, default=0)
    claimed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    payload: Mapped[str] = mapped_column(_JSON_TEXT)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class TraceRow(OrchestrationBase):
    __tablename__ = "orch_run_traces"
    __table_args__ = (UniqueConstraint("task_id", "seq", name="uk_orch_trace_task_seq"),)

    id: Mapped[int] = mapped_column(_ID, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(String(128), index=True)
    task_id: Mapped[str] = mapped_column(String(128), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    attempt: Mapped[int] = mapped_column(Integer)
    step: Mapped[int] = mapped_column(Integer)
    event: Mapped[str] = mapped_column(String(32))
    payload: Mapped[str] = mapped_column(_JSON_TEXT)
    at: Mapped[datetime] = mapped_column(DateTime)


class CheckpointRow(OrchestrationBase):
    __tablename__ = "orch_checkpoints"

    id: Mapped[int] = mapped_column(_ID, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(128), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    step: Mapped[int] = mapped_column(Integer)
    event: Mapped[str] = mapped_column(String(32))
    artifact_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payload: Mapped[str] = mapped_column(_JSON_TEXT)
    at: Mapped[datetime] = mapped_column(DateTime)


class ArtifactRow(OrchestrationBase):
    __tablename__ = "orch_artifacts"

    publish_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(String(128), index=True)
    version: Mapped[int] = mapped_column(Integer)
    incident_id: Mapped[str] = mapped_column(String(128), index=True)
    task_id: Mapped[str] = mapped_column(String(128), index=True)
    artifact_type: Mapped[str] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(_JSON_TEXT)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class SqlRunStore:
    def __init__(self, engine: Engine):
        self.engine = engine
        self._sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def create_schema(self) -> None:
        OrchestrationBase.metadata.create_all(self.engine)

    def drop_schema(self) -> None:
        OrchestrationBase.metadata.drop_all(self.engine)

    # ------------------------------------------------------------ Incident

    def create_incident(self, record: IncidentRecord) -> bool:
        with self._sessions.begin() as s:
            if s.get(IncidentRow, record.incident_id) is not None:
                return False
            s.add(IncidentRow(
                incident_id=record.incident_id, tenant_id=record.tenant_id, priority=record.alert.priority.value,
                status=record.status.value, status_reason=record.status_reason, version=record.version,
                alert=record.alert.model_dump_json(), created_at=_utc_naive(record.created_at),
                updated_at=_utc_naive(datetime.now(timezone.utc)),
            ))
        return True

    def get_incident(self, incident_id: str) -> IncidentRecord:
        with self._sessions() as s:
            row = s.get(IncidentRow, incident_id)
            if row is None:
                raise KeyError(incident_id)
            return IncidentRecord(row.incident_id, row.tenant_id, AlertSnapshot.model_validate_json(row.alert),
                                  IncidentStatus(row.status), row.version, _utc_aware(row.created_at),
                                  row.status_reason)

    def update_incident_status(self, incident_id: str, status: IncidentStatus, *, expected_version: int,
                               reason: str | None = None) -> bool:
        with self._sessions.begin() as s:
            result = s.execute(
                update(IncidentRow)
                .where(IncidentRow.incident_id == incident_id, IncidentRow.version == expected_version)
                .values(status=status.value, status_reason=reason, version=expected_version + 1,
                        updated_at=_utc_naive(datetime.now(timezone.utc)))
            )
            return result.rowcount == 1

    # ------------------------------------------------------------ 任务

    def create_task_if_absent(self, task: Task) -> bool:
        try:
            self.create_task(task)
            return True
        except IntegrityError:
            return False

    def tasks_for_incident(self, incident_id: str) -> list[Task]:
        with self._sessions() as s:
            rows = s.execute(select(TaskRow.payload).where(TaskRow.incident_id == incident_id)
                             .order_by(TaskRow.created_at, TaskRow.task_id)).scalars()
            return [Task.model_validate_json(p) for p in rows]

    def create_task(self, task: Task) -> None:
        now = _utc_naive(datetime.now(timezone.utc))
        with self._sessions.begin() as s:
            s.add(TaskRow(
                task_id=task.task_id, incident_id=task.incident_id, status=task.status.value,
                priority=task.priority.value, attempt=task.attempt, fence=0, claimed_by=task.claimed_by,
                lease_until=_utc_naive(task.lease_until), payload=task.model_dump_json(),
                created_at=now, updated_at=now,
            ))

    def get_task(self, task_id: str) -> Task:
        with self._sessions() as s:
            row = s.get(TaskRow, task_id)
            if row is None:
                raise KeyError(task_id)
            return Task.model_validate_json(row.payload)

    def fence_of(self, task_id: str) -> int:
        with self._sessions() as s:
            return s.execute(select(TaskRow.fence).where(TaskRow.task_id == task_id)).scalar_one()

    def tasks_with_status(self, statuses: Iterable[TaskStatus]) -> list[Task]:
        values = [s.value for s in statuses]
        with self._sessions() as s:
            rows = s.execute(select(TaskRow.payload).where(TaskRow.status.in_(values)).order_by(TaskRow.created_at)).scalars()
            return [Task.model_validate_json(p) for p in rows]

    def save_task(self, task: Task, *, fence: int, takeover: bool = False,
                  expect: frozenset[TaskStatus] | None = None) -> None:
        with self._sessions.begin() as s:
            self._save_task(s, task, fence=fence, takeover=takeover, expect=expect)

    def extend_lease(self, task_id: str, *, fence: int, lease_until: datetime) -> None:
        with self._sessions.begin() as s:
            row = self._lock_task(s, task_id, fence)
            task = Task.model_validate_json(row.payload).model_copy(update={"lease_until": lease_until})
            row.payload = task.model_dump_json()
            row.lease_until = _utc_naive(lease_until)
            row.updated_at = _utc_naive(datetime.now(timezone.utc))

    # ------------------------------------------------------------ Trace

    def append_trace(self, *, task: Task, fence: int, at: datetime, step: int,
                     event: TraceEventType, payload: dict[str, Any]) -> TraceEvent:
        with self._sessions.begin() as s:
            self._lock_task(s, task.task_id, fence)
            seq = (s.execute(select(func.max(TraceRow.seq)).where(TraceRow.task_id == task.task_id)).scalar() or 0) + 1
            s.add(TraceRow(
                incident_id=task.incident_id, task_id=task.task_id, seq=seq, attempt=task.attempt,
                step=step, event=event.value, payload=_dumps(payload), at=_utc_naive(at),
            ))
        return TraceEvent(seq, at, task.incident_id, task.task_id, task.attempt, step, event, dict(payload))

    def trace_for(self, task_id: str) -> tuple[TraceEvent, ...]:
        with self._sessions() as s:
            rows = s.execute(select(TraceRow).where(TraceRow.task_id == task_id).order_by(TraceRow.seq)).scalars()
            return tuple(
                TraceEvent(r.seq, _utc_aware(r.at), r.incident_id, r.task_id, r.attempt, r.step,
                           TraceEventType(r.event), json.loads(r.payload))
                for r in rows
            )

    # ------------------------------------------------------------ Checkpoint

    def save_checkpoint(self, checkpoint: Checkpoint, *, fence: int) -> None:
        with self._sessions.begin() as s:
            self._lock_task(s, checkpoint.task.task_id, fence)
            s.add(_checkpoint_row(checkpoint))

    def checkpoints(self, task_id: str) -> tuple[Checkpoint, ...]:
        with self._sessions() as s:
            rows = s.execute(select(CheckpointRow).where(CheckpointRow.task_id == task_id).order_by(CheckpointRow.id)).scalars()
            return tuple(_checkpoint_from_json(r.payload) for r in rows)

    # ------------------------------------------------------------ Artifact

    def publish_artifact(self, artifact: ArtifactV1, task: Task, checkpoint: Checkpoint, *, fence: int) -> None:
        with self._sessions.begin() as s:
            self._lock_task(s, task.task_id, fence)
            self._insert_artifact(s, artifact)
            self._save_task(s, task, fence=fence)
            s.add(_checkpoint_row(checkpoint))

    def get_artifact(self, publish_key: str) -> ArtifactV1 | None:
        with self._sessions() as s:
            row = s.get(ArtifactRow, publish_key)
            return ArtifactV1.model_validate_json(row.content) if row else None

    def get_artifact_by_id(self, artifact_id: str) -> ArtifactV1 | None:
        with self._sessions() as s:
            content = s.execute(select(ArtifactRow.content).where(ArtifactRow.artifact_id == artifact_id)
                                .order_by(ArtifactRow.version.desc()).limit(1)).scalar_one_or_none()
            return ArtifactV1.model_validate_json(content) if content else None

    def artifacts_for_incident(self, incident_id: str) -> list[ArtifactV1]:
        with self._sessions() as s:
            rows = s.execute(select(ArtifactRow.content).where(ArtifactRow.incident_id == incident_id)
                             .order_by(ArtifactRow.created_at, ArtifactRow.publish_key)).scalars()
            return [ArtifactV1.model_validate_json(c) for c in rows]

    # ------------------------------------------------------------ 决策记录（Coordinator / 处置计划 / Safety）

    def publish_decision(self, decision: DecisionRecord, report: ArtifactV1 | None, task: Task,
                         checkpoint: Checkpoint, *, fence: int) -> None:
        """决策、最终报告、任务状态、Checkpoint 在同一事务内写入。"""
        with self._sessions.begin() as s:
            self._lock_task(s, task.task_id, fence)
            if report is not None:
                self._insert_artifact(s, report)
            self._insert_decision(s, decision)
            self._save_task(s, task, fence=fence)
            s.add(_checkpoint_row(checkpoint))

    def save_decision(self, decision: DecisionRecord) -> bool:
        with self._sessions.begin() as s:
            return self._insert_decision(s, decision)

    def decisions_for(self, incident_id: str) -> list[CoordinatorDecision]:
        return self.records_for(incident_id, CoordinatorDecision)

    def records_for(self, incident_id: str, record_type):
        with self._sessions() as s:
            rows = s.execute(select(DecisionRow.content)
                             .where(DecisionRow.incident_id == incident_id,
                                    DecisionRow.record_type == record_type.RECORD_TYPE)
                             .order_by(DecisionRow.id)).scalars()
            return [record_type.model_validate_json(c) for c in rows]

    def _insert_decision(self, s: Session, decision: DecisionRecord) -> bool:
        existing = s.execute(select(DecisionRow.content, DecisionRow.record_type)
                             .where(DecisionRow.decision_id == decision.decision_id)).one_or_none()
        if existing is not None:
            content, record_type = existing
            if record_type != decision.RECORD_TYPE or type(decision).model_validate_json(content) != decision:
                raise ArtifactConflict(decision.decision_id)
            return False
        kind = getattr(decision, "kind", None)
        s.add(DecisionRow(decision_id=decision.decision_id, incident_id=decision.incident_id,
                          task_id=decision.task_id, record_type=decision.RECORD_TYPE,
                          kind=kind.value if kind is not None else decision.RECORD_TYPE.upper(),
                          content=decision.model_dump_json(), created_at=_utc_naive(datetime.now(timezone.utc))))
        return True

    # ------------------------------------------------------------ 人工审批

    def save_approval(self, approval: ApprovalRecord) -> bool:
        with self._sessions.begin() as s:
            existing = s.get(ApprovalRow, approval.approval_id)
            if existing is not None:
                if ApprovalRecord.model_validate_json(existing.content) != approval:
                    raise ArtifactConflict(approval.approval_id)
                return False
            s.add(ApprovalRow(approval_id=approval.approval_id, incident_id=approval.incident_id,
                              action_id=approval.action_id, status=approval.status.value,
                              approver_id=approval.approver_id, content=approval.model_dump_json(),
                              decided_at=_utc_naive(approval.decided_at), expires_at=_utc_naive(approval.expires_at)))
            return True

    def approvals_for(self, incident_id: str) -> list[ApprovalRecord]:
        with self._sessions() as s:
            rows = s.execute(select(ApprovalRow.content).where(ApprovalRow.incident_id == incident_id)
                             .order_by(ApprovalRow.decided_at, ApprovalRow.approval_id)).scalars()
            return [ApprovalRecord.model_validate_json(c) for c in rows]

    def _insert_artifact(self, s: Session, artifact: ArtifactV1) -> None:
        existing = s.get(ArtifactRow, artifact.publish_key)
        if existing is not None:
            if ArtifactV1.model_validate_json(existing.content) != artifact:
                raise ArtifactConflict(artifact.publish_key)
            return
        s.add(ArtifactRow(
            publish_key=artifact.publish_key, artifact_id=artifact.artifact_id, version=artifact.version,
            incident_id=artifact.incident_id, task_id=artifact.task_id, artifact_type=artifact.artifact_type,
            content=artifact.model_dump_json(), created_at=_utc_naive(datetime.now(timezone.utc)),
        ))

    # ------------------------------------------------------------ 内部

    def _lock_task(self, s: Session, task_id: str, fence: int) -> TaskRow:
        row = s.execute(select(TaskRow).where(TaskRow.task_id == task_id).with_for_update()).scalar_one_or_none()
        if row is None:
            raise KeyError(task_id)
        if row.fence != fence:
            raise StaleFence(f"{task_id} fence {fence} 已失效（当前 {row.fence}）")
        return row

    def _save_task(self, s: Session, task: Task, *, fence: int, takeover: bool = False,
                   expect: frozenset[TaskStatus] | None = None) -> None:
        stmt = update(TaskRow).where(TaskRow.task_id == task.task_id)
        stmt = stmt.where(TaskRow.fence < fence) if takeover else stmt.where(TaskRow.fence == fence)
        if expect is not None:
            stmt = stmt.where(TaskRow.status.in_([e.value for e in expect]))
        result = s.execute(stmt.values(
            status=task.status.value, attempt=task.attempt, fence=fence, claimed_by=task.claimed_by,
            lease_until=_utc_naive(task.lease_until), payload=task.model_dump_json(),
            updated_at=_utc_naive(datetime.now(timezone.utc)),
        ))
        # 依赖匹配行数（pymysql 方言默认开启 FOUND_ROWS），值未变化也算匹配。
        if result.rowcount != 1:
            if s.get(TaskRow, task.task_id) is None:
                raise KeyError(task.task_id)
            raise StaleFence(f"{task.task_id} 写入被拒绝：fence={fence} takeover={takeover} expect={expect}")


def _checkpoint_row(cp: Checkpoint) -> CheckpointRow:
    return CheckpointRow(
        task_id=cp.task.task_id, attempt=cp.task.attempt, step=cp.step, event=cp.event.value,
        artifact_id=cp.artifact_id, payload=_checkpoint_to_json(cp), at=_utc_naive(cp.at),
    )


def _checkpoint_to_json(cp: Checkpoint) -> str:
    return _dumps({
        "task": json.loads(cp.task.model_dump_json()),
        "event": cp.event.value,
        "step": cp.step,
        "context_version": cp.context_version,
        "evidence_ids": list(cp.evidence_ids),
        "usage": cp.usage,
        "at": cp.at.isoformat(),
        "artifact_id": cp.artifact_id,
        "tool": cp.tool,
        "tool_args": cp.tool_args,
        "observation": json.loads(cp.observation.model_dump_json()) if cp.observation else None,
    })


def _checkpoint_from_json(raw: str) -> Checkpoint:
    data = json.loads(raw)
    return Checkpoint(
        task=Task.model_validate(data["task"]),
        event=CheckpointEvent(data["event"]),
        step=data["step"],
        context_version=data["context_version"],
        evidence_ids=tuple(data["evidence_ids"]),
        usage=data["usage"],
        at=datetime.fromisoformat(data["at"]),
        artifact_id=data["artifact_id"],
        tool=data["tool"],
        tool_args=data["tool_args"],
        observation=Observation.model_validate(data["observation"]) if data["observation"] else None,
    )


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _utc_naive(value: datetime | None) -> datetime | None:
    """MySQL DATETIME 不带时区，统一按 UTC 存储。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _utc_aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
