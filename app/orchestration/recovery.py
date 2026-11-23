"""RecoveryJob：回收过期租约、重建 Redis 队列。

1. 过期租约：MySQL 中 CLAIMED / RUNNING 的任务，只有同时满足
   “MySQL lease_until 已过期” 和 “Redis 里已没有租约” 才判定为 Worker 掉线。
   只看 Redis 会因为 Redis 瞬时故障误杀活着的 Worker（文档 16.2.1）。
   接管时先拿一个新的 fencing token 写入，旧 Worker 之后的任何写入都会被拒绝。
2. 队列重建：MySQL 中 READY 但不在 Redis 队列里的任务重新入队（Redis 数据丢失、入队失败）。
   重复入队是安全的：认领脚本会跳过仍持有租约的任务，Worker 也会跳过非 READY 的任务。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from app.contracts.task import TaskStatus
from app.orchestration.store import RunStore, StaleFence, TraceEventType
from app.orchestration.worker import TaskQueue, _ms, retry_or_dead_letter

LEASED = frozenset({TaskStatus.CLAIMED, TaskStatus.RUNNING})


@dataclass
class RecoveryReport:
    expired: list[str] = field(default_factory=list)
    requeued_after_expiry: list[str] = field(default_factory=list)
    dead_lettered: list[str] = field(default_factory=list)
    rebuilt: list[str] = field(default_factory=list)
    skipped_live_lease: list[str] = field(default_factory=list)


class RecoveryJob:
    def __init__(self, store: RunStore, queue: TaskQueue, *, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.store = store
        self.queue = queue
        self.clock = clock

    def run_once(self) -> RecoveryReport:
        report = RecoveryReport()
        now = self.clock()

        for task in self.store.tasks_with_status(LEASED):
            if task.lease_until is not None and task.lease_until > now:
                continue
            if self.queue.lease_holder(task.task_id) is not None:
                report.skipped_live_lease.append(task.task_id)
                continue
            fence = self.queue.next_fence()
            expired = task.transition(TaskStatus.LEASE_EXPIRED, error=f"租约过期，原持有者 {task.claimed_by}")
            try:
                self.store.save_task(expired, fence=fence, takeover=True, expect=LEASED)
            except StaleFence:
                continue  # 期间任务已被推进，由新的状态为准
            self.store.append_trace(task=expired, fence=fence, at=now, step=0, event=TraceEventType.LEASE_EXPIRED,
                                    payload={"previous_worker": task.claimed_by, "attempt": task.attempt})
            report.expired.append(task.task_id)
            final = retry_or_dead_letter(self.store, self.queue, expired, fence=fence, now=now, retryable=True)
            (report.requeued_after_expiry if final.status is TaskStatus.READY else report.dead_lettered).append(task.task_id)

        queued = self.queue.queued_ids()
        for task in self.store.tasks_with_status({TaskStatus.READY}):
            if task.task_id not in queued and self.queue.lease_holder(task.task_id) is None:
                self.queue.enqueue(task.task_id, task.priority, _ms(now))
                report.rebuilt.append(task.task_id)
        return report
