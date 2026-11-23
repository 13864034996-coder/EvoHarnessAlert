"""Harness / Agent Loop / Runtime 之间的数据合同。

- ActionProposal：Loop -> Harness，下一步想做什么；
- Observation：Runtime -> Harness，动作执行结果和证据；
- ArtifactV1：Agent 之间唯一的交接对象；
- Task：任务板上的工作单元及其状态机；
- ReplayFixture：冻结回放样例。
"""

from app.contracts.action import ActionProposal, ActionType
from app.contracts.artifact import ArtifactV1, Fact, Hypothesis, HypothesisStatus, NextTaskProposal
from app.contracts.common import AlertType, Capability, EvidenceKind, RiskLevel, Severity
from app.contracts.evidence import EvidenceRecord, EvidenceRef
from app.contracts.observation import Observation, ObservationStatus, RuntimeMeta
from app.contracts.replay import ReplayFixture, iter_fixtures, load_fixture
from app.contracts.task import InvalidTransition, Stage, Task, TaskBudget, TaskKind, TaskStatus

__all__ = [
    "ActionProposal",
    "ActionType",
    "AlertType",
    "ArtifactV1",
    "Capability",
    "EvidenceKind",
    "EvidenceRecord",
    "EvidenceRef",
    "Fact",
    "Hypothesis",
    "HypothesisStatus",
    "InvalidTransition",
    "NextTaskProposal",
    "Observation",
    "ObservationStatus",
    "ReplayFixture",
    "RiskLevel",
    "RuntimeMeta",
    "Severity",
    "Stage",
    "Task",
    "TaskBudget",
    "TaskKind",
    "TaskStatus",
    "iter_fixtures",
    "load_fixture",
]
