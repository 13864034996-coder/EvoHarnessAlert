"""Task：任务板上的一项工作，以及它的状态机。

只有 Harness 能推进 Task 状态。这里把合法迁移写成表，
Harness、Redis 队列和 MySQL 持久化都调用 Task.transition，不各自判断。

状态图（文档 8.7，补充了 DEAD_LETTER 终态）：

    BLOCKED -> READY -> CLAIMED -> RUNNING -> ARTIFACT_PUBLISHED -> COMPLETED
              |           |
              |           +-> FAILED --------+--> RETRY_SCHEDULED -> READY
              +-----------+-> LEASE_EXPIRED -+--> DEAD_LETTER
    非终态 -> CANCELLED
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import Field, model_validator

from app.contracts.common import Capability, ContractModel, Severity

DEFAULT_MAX_ATTEMPTS = 3


class Stage(str, Enum):
    """固定生命周期阶段（文档 0 章 fixed_stages），由 Harness 按顺序推进。"""

    NORMALIZE_AND_DEDUPLICATE = "normalize_and_deduplicate"
    VERIFY_IMPACT = "verify_impact"
    COORDINATOR_PLANNING = "coordinator_planning"
    INITIAL_TASK_DISPATCH = "initial_task_dispatch"
    DYNAMIC_EVIDENCE_COLLECTION = "dynamic_evidence_collection"
    COORDINATOR_SYNTHESIS = "coordinator_synthesis"
    SAFETY_REVIEW = "safety_review"
    HUMAN_APPROVAL_IF_REQUIRED = "human_approval_if_required"
    RECOVERY_VERIFICATION = "recovery_verification"
    RESOLVE_OR_ESCALATE = "resolve_or_escalate"


class TaskKind(str, Enum):
    PLANNING = "planning"            # Coordinator 产出 Task Plan
    SKILL = "skill"                  # 四类流程 Skill（Problem/Event/Business/Host），可跨多种取证能力
    EVIDENCE = "evidence"            # 专家 Agent 取证，必须带 capability
    SYNTHESIS = "synthesis"          # Coordinator 汇总
    SAFETY_REVIEW = "safety_review"
    REPORT = "report"
    REMEDIATION = "remediation"      # 生成处置计划（只提议，不执行）
    EXECUTION = "execution"          # 执行已授权的动作（确定性执行器，不经模型决策）
    VERIFICATION = "verification"    # 按计划里的阈值做恢复验证


class TaskStatus(str, Enum):
    BLOCKED = "BLOCKED"          # 依赖未完成，不入队
    READY = "READY"
    CLAIMED = "CLAIMED"
    RUNNING = "RUNNING"
    ARTIFACT_PUBLISHED = "ARTIFACT_PUBLISHED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    DEAD_LETTER = "DEAD_LETTER"
    CANCELLED = "CANCELLED"


TERMINAL_STATUSES = frozenset({TaskStatus.COMPLETED, TaskStatus.DEAD_LETTER, TaskStatus.CANCELLED})
LEASED_STATUSES = frozenset({TaskStatus.CLAIMED, TaskStatus.RUNNING})

ALLOWED_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.BLOCKED: frozenset({TaskStatus.READY}),
    TaskStatus.READY: frozenset({TaskStatus.CLAIMED}),
    TaskStatus.CLAIMED: frozenset({TaskStatus.RUNNING, TaskStatus.LEASE_EXPIRED}),
    TaskStatus.RUNNING: frozenset({TaskStatus.ARTIFACT_PUBLISHED, TaskStatus.FAILED, TaskStatus.LEASE_EXPIRED}),
    TaskStatus.ARTIFACT_PUBLISHED: frozenset({TaskStatus.COMPLETED}),
    TaskStatus.FAILED: frozenset({TaskStatus.RETRY_SCHEDULED, TaskStatus.DEAD_LETTER}),
    TaskStatus.LEASE_EXPIRED: frozenset({TaskStatus.RETRY_SCHEDULED, TaskStatus.DEAD_LETTER}),
    TaskStatus.RETRY_SCHEDULED: frozenset({TaskStatus.READY}),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.DEAD_LETTER: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}


class InvalidTransition(ValueError):
    """非法的状态迁移。"""


class TaskBudget(ContractModel):
    """单个任务的执行上限；Harness 在每一步前检查剩余额度。"""

    model_calls: int = Field(ge=1)
    tool_calls: int = Field(ge=0)
    input_tokens: int = Field(ge=1)
    output_tokens: int = Field(ge=1)
    wall_clock_seconds: int = Field(ge=1)


class Task(ContractModel):
    task_id: str = Field(min_length=1)
    incident_id: str = Field(min_length=1)
    kind: TaskKind
    stage: Stage
    capability: Capability | None = None
    goal: str = Field(min_length=1, max_length=300)
    priority: Severity
    status: TaskStatus = TaskStatus.READY
    skill_version: str = Field(min_length=1)
    budget: TaskBudget
    deadline_at: datetime
    idempotency_key: str = Field(min_length=8)

    attempt: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=DEFAULT_MAX_ATTEMPTS, ge=1)
    claimed_by: str | None = None
    lease_until: datetime | None = None
    depends_on: tuple[str, ...] = ()
    input_artifact_ids: tuple[str, ...] = ()
    last_error: str | None = None

    @model_validator(mode="after")
    def _check_invariants(self) -> "Task":
        if self.kind is TaskKind.EVIDENCE and self.capability is None:
            raise ValueError("取证任务必须指定 capability")
        if self.kind is not TaskKind.EVIDENCE and self.capability is not None:
            raise ValueError("只有取证任务可以指定 capability")
        if self.task_id in self.depends_on:
            raise ValueError("任务不能依赖自身")
        if self.status is TaskStatus.BLOCKED and not self.depends_on:
            raise ValueError("BLOCKED 任务必须有 depends_on")
        leased = self.status in LEASED_STATUSES
        if leased and (not self.claimed_by or self.lease_until is None):
            raise ValueError(f"{self.status.value} 状态必须有 claimed_by 和 lease_until")
        if not leased and (self.claimed_by or self.lease_until):
            raise ValueError(f"{self.status.value} 状态不能持有租约")
        if self.attempt > self.max_attempts:
            raise ValueError("attempt 超过 max_attempts")
        return self

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def attempts_exhausted(self) -> bool:
        return self.attempt >= self.max_attempts

    def transition(
        self,
        to: TaskStatus,
        *,
        worker_id: str | None = None,
        lease_until: datetime | None = None,
        error: str | None = None,
    ) -> "Task":
        """返回迁移后的新 Task；非法迁移抛 InvalidTransition。"""
        if to is TaskStatus.CANCELLED:
            if self.is_terminal:
                raise InvalidTransition(f"{self.status.value} 已是终态，不能取消")
        elif to not in ALLOWED_TRANSITIONS[self.status]:
            raise InvalidTransition(f"{self.status.value} -> {to.value} 不合法")

        update: dict = {"status": to}

        if to is TaskStatus.CLAIMED:
            if not worker_id or lease_until is None:
                raise InvalidTransition("CLAIMED 需要 worker_id 和 lease_until")
            if self.attempts_exhausted:
                raise InvalidTransition("尝试次数已用尽，不能再认领")
            update.update(claimed_by=worker_id, lease_until=lease_until, attempt=self.attempt + 1)
        elif to is TaskStatus.RUNNING:
            # 只有当前持有租约的 Worker 能把任务推进到 RUNNING。
            if worker_id != self.claimed_by:
                raise InvalidTransition(f"Worker {worker_id} 未持有该任务租约")
        elif to is TaskStatus.RETRY_SCHEDULED and self.attempts_exhausted:
            raise InvalidTransition("尝试次数已用尽，只能进入 DEAD_LETTER")

        if to not in LEASED_STATUSES:
            update.update(claimed_by=None, lease_until=None)
        if to in (TaskStatus.FAILED, TaskStatus.LEASE_EXPIRED, TaskStatus.DEAD_LETTER) and error:
            update["last_error"] = error

        # model_validate 而不是 model_copy：让迁移后的对象重新经过不变量校验。
        return Task.model_validate({**self.model_dump(), **update})
