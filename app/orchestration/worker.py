"""Worker：从优先级队列认领任务，交给 Harness 执行，并处理失败后的重试或死信。

一次 run_once 的流程：
    Redis 原子认领（拿到 fencing token）
    -> 从 MySQL 读取任务；不是 READY 说明是陈旧队列项，直接放弃
    -> Harness 执行（每步续租；被接管则停手）
    -> 可重试的失败：RETRY_SCHEDULED -> READY 并重新入队；否则进入 DEAD_LETTER
    -> 释放租约

进程被强杀（BaseException）时不释放租约：租约自然过期后由 RecoveryJob 接管，
这和真实的 kill -9 行为一致。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Protocol

from app.contracts.common import Severity
from app.contracts.replay import AlertSnapshot
from app.contracts.task import Task, TaskStatus
from app.orchestration.harness import (
    ActionAuthorizer,
    AgentHarness,
    Claim,
    DecisionValidator,
    OutcomeStatus,
    TaskOutcome,
)
from app.orchestration.loop import AgentLoop
from app.orchestration.queue import QueueClaim
from app.orchestration.runtime import Runtime
from app.orchestration.store import RunStore, TraceEventType
from app.orchestration.tools import AgentProfile


class TaskQueue(Protocol):
    def enqueue(self, task_id: str, priority: Severity, enqueued_at_ms: int) -> bool: ...
    def claim(self, worker_id: str, priorities: Iterable[Severity], lease_ms: int) -> QueueClaim | None: ...
    def renew(self, claim: QueueClaim, lease_ms: int) -> bool: ...
    def release(self, claim: QueueClaim) -> bool: ...
    def lease_holder(self, task_id: str) -> str | None: ...
    def next_fence(self) -> int: ...
    def queued_ids(self) -> set[str]: ...


@dataclass(frozen=True)
class TaskAssignment:
    """执行一个任务所需的外部输入：告警快照、Agent 能力边界、Loop 实现。"""

    alert: AlertSnapshot
    profile: AgentProfile
    loop: AgentLoop
    decision_validator: DecisionValidator | None = None
    action_authorizer: ActionAuthorizer | None = None


Resolver = Callable[[Task], TaskAssignment]


@dataclass(frozen=True)
class WorkerResult:
    task_id: str
    outcome: TaskOutcome | None
    final_status: TaskStatus
    skipped_reason: str | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ms(at: datetime) -> int:
    return int(at.timestamp() * 1000)


def submit_task(store: RunStore, queue: TaskQueue, task: Task, *, now: datetime) -> None:
    """新任务先落 MySQL 再入 Redis：入队失败也能被 RecoveryJob 按 READY 状态补回。"""
    store.create_task(task)
    queue.enqueue(task.task_id, task.priority, _ms(now))


def retry_or_dead_letter(store: RunStore, queue: TaskQueue, task: Task, *, fence: int, now: datetime,
                         retryable: bool, step: int = 0) -> Task:
    """把 FAILED / LEASE_EXPIRED 的任务送去重试或死信。调用方必须持有当前 fence。"""
    if retryable and not task.attempts_exhausted:
        task = task.transition(TaskStatus.RETRY_SCHEDULED)
        store.save_task(task, fence=fence)
        store.append_trace(task=task, fence=fence, at=now, step=step, event=TraceEventType.RETRY_SCHEDULED,
                           payload={"attempt": task.attempt, "max_attempts": task.max_attempts})
        task = task.transition(TaskStatus.READY)
        store.save_task(task, fence=fence)
        queue.enqueue(task.task_id, task.priority, _ms(now))
        return task
    task = task.transition(TaskStatus.DEAD_LETTER, error=task.last_error)
    store.save_task(task, fence=fence)
    store.append_trace(task=task, fence=fence, at=now, step=step, event=TraceEventType.DEAD_LETTERED,
                       payload={"attempt": task.attempt, "last_error": task.last_error, "retryable": retryable})
    return task


class _QueueLease:
    def __init__(self, queue: TaskQueue, claim: QueueClaim, lease_ms: int):
        self.queue, self.claim, self.lease_ms = queue, claim, lease_ms

    def renew(self) -> bool:
        return self.queue.renew(self.claim, self.lease_ms)


class Worker:
    def __init__(self, worker_id: str, *, queue: TaskQueue, store: RunStore, runtime: Runtime, resolver: Resolver,
                 priorities: Iterable[Severity], lease_ms: int = 90_000, heartbeat_seconds: float = 30,
                 clock: Callable[[], datetime] = _utcnow):
        self.worker_id = worker_id
        self.queue = queue
        self.store = store
        self.resolver = resolver
        self.priorities = tuple(priorities)
        self.lease_ms = lease_ms
        self.clock = clock
        self.harness = AgentHarness(runtime, store=store, clock=clock, worker_id=worker_id,
                                    lease_seconds=lease_ms / 1000, heartbeat_seconds=heartbeat_seconds)

    def run_once(self) -> WorkerResult | None:
        qc = self.queue.claim(self.worker_id, self.priorities, self.lease_ms)
        if qc is None:
            return None
        try:
            result = self._process(qc)
        except Exception:
            self.queue.release(qc)
            raise
        self.queue.release(qc)
        return result

    def _process(self, qc: QueueClaim) -> WorkerResult:
        task = self.store.get_task(qc.task_id)
        if task.status is not TaskStatus.READY:
            return WorkerResult(task.task_id, None, task.status, f"陈旧队列项，当前状态 {task.status.value}")

        assignment = self.resolver(task)
        claim = Claim(self.worker_id, qc.fence, self.clock() + timedelta(milliseconds=self.lease_ms))
        outcome = self.harness.run_task(task, assignment.alert, assignment.profile, assignment.loop,
                                        claim=claim, lease=_QueueLease(self.queue, qc, self.lease_ms),
                                        decision_validator=assignment.decision_validator,
                                        action_authorizer=assignment.action_authorizer)
        final = outcome.task
        if outcome.status is OutcomeStatus.FAILED:
            final = retry_or_dead_letter(self.store, self.queue, outcome.task, fence=qc.fence, now=self.clock(),
                                         retryable=outcome.retryable)
        return WorkerResult(task.task_id, outcome, final.status)
