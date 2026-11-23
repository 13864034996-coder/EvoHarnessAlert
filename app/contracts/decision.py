"""CoordinatorDecision：Coordinator 的唯一输出（Task Plan / Decision Record）。

Coordinator 不调工具、不改状态，只提出决策；Harness 校验后落库，
IncidentOrchestrator 再按决策创建任务、推进 Incident。

四种决策：
- PLAN：首轮任务计划（只能由规划任务产出）；
- REQUEST_EVIDENCE：汇总后发现缺口，追加一轮取证任务；
- CONCLUDE：采纳若干 Artifact，并附一份最终根因报告；
- ESCALATE：证据冲突或无法收敛，升级人工。
"""

from __future__ import annotations

from enum import Enum
from typing import ClassVar, Literal

from pydantic import Field, model_validator

from app.contracts.common import Capability, ContractModel
from app.contracts.task import TaskKind


class SkillName(str, Enum):
    """四类流程 Skill，对应四类告警入口（文档 13 章）。"""

    PROBLEM = "problem"
    EVENT = "event"
    BUSINESS = "business"
    HOST = "host"


class DecisionKind(str, Enum):
    PLAN = "PLAN"
    REQUEST_EVIDENCE = "REQUEST_EVIDENCE"
    CONCLUDE = "CONCLUDE"
    ESCALATE = "ESCALATE"


class PlannedTask(ContractModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,31}$", description="计划内唯一标识，用于 depends_on")
    kind: TaskKind
    skill: SkillName | None = None
    capability: Capability | None = None
    goal: str = Field(min_length=1, max_length=300)
    depends_on: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _shape(self) -> "PlannedTask":
        if self.kind not in (TaskKind.SKILL, TaskKind.EVIDENCE):
            raise ValueError("计划中的任务只能是 skill 或 evidence")
        if self.kind is TaskKind.SKILL and (self.skill is None or self.capability is not None):
            raise ValueError("skill 任务必须且只能指定 skill")
        if self.kind is TaskKind.EVIDENCE and (self.capability is None or self.skill is not None):
            raise ValueError("evidence 任务必须且只能指定 capability")
        if self.key in self.depends_on:
            raise ValueError("任务不能依赖自身")
        return self


class CoordinatorDecision(ContractModel):
    RECORD_TYPE: ClassVar[str] = "coordinator"

    schema_version: Literal["DecisionV1"] = "DecisionV1"
    # 以下身份字段由 Harness 注入。
    decision_id: str = Field(min_length=1)
    incident_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    producer_agent: str = Field(min_length=1)

    kind: DecisionKind
    rationale: str = Field(min_length=1, max_length=1000)
    tasks: tuple[PlannedTask, ...] = ()
    accepted_artifact_ids: tuple[str, ...] = ()
    rejected_artifact_ids: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    # CONCLUDE 时由 Harness 填入：同一次发布里写入的最终报告 Artifact。
    report_artifact_id: str | None = None

    @model_validator(mode="after")
    def _shape(self) -> "CoordinatorDecision":
        planning = self.kind in (DecisionKind.PLAN, DecisionKind.REQUEST_EVIDENCE)
        if planning and not self.tasks:
            raise ValueError(f"{self.kind.value} 必须包含 tasks")
        if not planning and self.tasks:
            raise ValueError(f"{self.kind.value} 不能包含 tasks")
        if self.kind is DecisionKind.CONCLUDE and not self.accepted_artifact_ids:
            raise ValueError("CONCLUDE 必须采纳至少一个 Artifact")
        if self.kind is not DecisionKind.CONCLUDE and (self.accepted_artifact_ids or self.report_artifact_id):
            raise ValueError("只有 CONCLUDE 可以采纳 Artifact 或附带报告")
        if set(self.accepted_artifact_ids) & set(self.rejected_artifact_ids):
            raise ValueError("同一 Artifact 不能既采纳又驳回")

        keys = [t.key for t in self.tasks]
        if len(keys) != len(set(keys)):
            raise ValueError("tasks 中 key 重复")
        known = set(keys)
        for t in self.tasks:
            missing = set(t.depends_on) - known
            if missing:
                raise ValueError(f"任务 {t.key} 依赖了计划中不存在的 {sorted(missing)}")
        _assert_acyclic({t.key: t.depends_on for t in self.tasks})
        return self


def _assert_acyclic(graph: dict[str, tuple[str, ...]]) -> None:
    state: dict[str, int] = {}  # 1=访问中 2=完成

    def visit(node: str) -> None:
        if state.get(node) == 2:
            return
        if state.get(node) == 1:
            raise ValueError(f"任务依赖存在环：{node}")
        state[node] = 1
        for dep in graph[node]:
            visit(dep)
        state[node] = 2

    for node in graph:
        visit(node)
