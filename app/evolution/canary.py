"""影子评测与灰度守护。

影子（shadow）：取生产任务 Checkpoint 里录下的工具调用与返回，用候选版本在隔离的内存存储里重放同一任务，
和生产版本的产出对比。只读生产存储、不写；候选调用了生产没录到的工具时返回 NOT_RECORDED，不伪造数据。

灰度守护（canary guard）：按 Skill 版本统计生产任务的结果，候选明显更差时自动回滚；转正必须显式调用。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from app.contracts.artifact import ArtifactV1, HypothesisStatus
from app.contracts.decision import SkillName
from app.contracts.observation import Observation, ObservationStatus
from app.contracts.task import Task, TaskStatus
from app.evolution.registry import SkillRegistry
from app.orchestration.harness import AgentHarness
from app.orchestration.runtime import _failure
from app.orchestration.store import CheckpointEvent, MemoryRunStore, RunStore
from app.orchestration.tools import SKILL_PROFILES, profile_for_version

GAP_TYPE = "evidence_gap_report"


def _key(tool: str, args: dict[str, Any]) -> str:
    return tool + json.dumps(args, sort_keys=True, ensure_ascii=False)


class RecordedRuntime:
    def __init__(self, recorded: dict[str, Observation]):
        self.recorded = recorded
        self.misses: list[str] = []

    def execute(self, tool: str, args: dict[str, Any]) -> Observation:
        obs = self.recorded.get(_key(tool, args))
        if obs is None:
            self.misses.append(tool)
            return _failure(tool, ObservationStatus.ERROR, "NOT_RECORDED", "影子评测：生产任务没有录到这次调用")
        return obs


@dataclass(frozen=True)
class ShadowComparison:
    task_id: str
    production_version: str
    candidate_version: str
    production_asserted: tuple[frozenset[str], ...]
    candidate_asserted: tuple[frozenset[str], ...]
    candidate_published: bool
    unrecorded_calls: int

    @property
    def agrees(self) -> bool:
        """两边都没有下结论，或候选的某个已断言假设与生产的某个已断言假设支持证据重合 ≥ 50%。"""
        if not self.production_asserted and not self.candidate_asserted:
            return True
        return any(len(p & c) / max(len(p | c), 1) >= 0.5 for p in self.production_asserted
                   for c in self.candidate_asserted)


def _asserted(artifact: ArtifactV1 | None) -> tuple[frozenset[str], ...]:
    if artifact is None:
        return ()
    return tuple(frozenset(h.supporting_evidence) for h in artifact.hypotheses
                 if h.status in (HypothesisStatus.LIKELY, HypothesisStatus.CONFIRMED))


def shadow_compare(store: RunStore, task_id: str, candidate_version: str, loop_factory) -> ShadowComparison:
    task = store.get_task(task_id)
    recorded = {_key(cp.tool, cp.tool_args or {}): cp.observation for cp in store.checkpoints(task_id)
                if cp.event is CheckpointEvent.TOOL_CALL_COMPLETED and cp.observation is not None and cp.tool}
    production = next((a for a in store.artifacts_for_incident(task.incident_id) if a.task_id == task_id), None)
    alert = store.get_incident(task.incident_id).alert

    shadow_store = MemoryRunStore()  # 隔离：影子运行的一切都写在这里
    now = datetime.now(timezone.utc)
    shadow_task = Task(task_id=f"shadow:{task_id}", incident_id=task.incident_id, kind=task.kind, stage=task.stage,
                       goal=task.goal, priority=task.priority, skill_version=candidate_version, budget=task.budget,
                       deadline_at=now + timedelta(seconds=task.budget.wall_clock_seconds),
                       idempotency_key=f"shadow:{task_id}:{candidate_version}")
    shadow_store.create_task(shadow_task)
    runtime = RecordedRuntime(recorded)
    profile = profile_for_version(candidate_version)
    outcome = AgentHarness(runtime, store=shadow_store, clock=lambda: datetime.now(timezone.utc)).run_task(
        shadow_task, alert, profile, loop_factory(shadow_task, profile))
    artifact = outcome.artifact if outcome.artifact and outcome.artifact.artifact_type != GAP_TYPE else None
    return ShadowComparison(task_id, task.skill_version, candidate_version, _asserted(production),
                            _asserted(artifact), artifact is not None, len(runtime.misses))


# ---------------------------------------------------------------- 灰度守护

@dataclass(frozen=True)
class VersionStats:
    version: str
    tasks: int
    gap_or_failed: int

    @property
    def bad_rate(self) -> float:
        return self.gap_or_failed / self.tasks if self.tasks else 0.0


def version_stats(store: RunStore, versions: tuple[str, ...]) -> dict[str, VersionStats]:
    done = store.tasks_with_status({TaskStatus.ARTIFACT_PUBLISHED, TaskStatus.COMPLETED, TaskStatus.DEAD_LETTER})
    stats = {}
    for v in versions:
        tasks = [t for t in done if t.skill_version == v]
        bad = 0
        for t in tasks:
            if t.status is TaskStatus.DEAD_LETTER:
                bad += 1
                continue
            art = next((a for a in store.artifacts_for_incident(t.incident_id) if a.task_id == t.task_id), None)
            bad += art is None or art.artifact_type == GAP_TYPE
        stats[v] = VersionStats(v, len(tasks), bad)
    return stats


def guard_canary(registry: SkillRegistry, store: RunStore, skill: SkillName, *, min_tasks: int = 20,
                 tolerance: float = 0.10) -> str:
    """返回 NO_CANARY / INSUFFICIENT / ROLLED_BACK / HEALTHY；候选比激活版本差超过 tolerance 时自动回滚。"""
    canary = registry.canary(skill)
    if canary is None:
        return "NO_CANARY"
    active = registry.active(skill)
    stats = version_stats(store, (active.version, canary.version))
    c, a = stats[canary.version], stats[active.version]
    if c.tasks < min_tasks:
        return "INSUFFICIENT"
    if c.bad_rate > a.bad_rate + tolerance:
        registry.rollback(canary.version, actor="canary-guard",
                          reason=f"灰度缺口/失败率 {c.bad_rate:.0%} 高于激活版本 {a.bad_rate:.0%} 超过 {tolerance:.0%}")
        return "ROLLED_BACK"
    return "HEALTHY"


__all__ = ["RecordedRuntime", "ShadowComparison", "guard_canary", "shadow_compare", "version_stats", "replace",
           "SKILL_PROFILES"]
