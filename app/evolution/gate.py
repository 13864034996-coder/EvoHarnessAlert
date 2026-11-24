"""离线门槛：同一批样例上，基线版本与候选版本各跑 N 次，按预先写定的规则判定。

规则（写在代码里，评测前就确定）：
- dev：候选全部检查通过的运行数 ≥ 基线，且任何一个样例的通过数下降都不超过 1；
- holdout：候选通过数 ≥ 基线（不允许任何退步）；留出集没有样例用到该 Skill 时记为“不适用”并如实写入记录。
基础设施失败（网络中断、余额不足）直接中止评测，不计入任何一方。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable

from app.contracts.common import Severity
from app.contracts.decision import SkillName
from app.contracts.replay import ReplayFixture
from app.evolution.registry import GateResult
from app.orchestration import (
    SLOT_PRIORITIES,
    IncidentOrchestrator,
    MemoryRunStore,
    MemoryTaskQueue,
    ReplayRuntime,
    Worker,
    drive,
    evaluate_incident,
    route,
)
from app.orchestration.tools import SKILL_PROFILES

INFRA_MARKERS = ("网络错误", "HTTP 402", "HTTP 429")


class InfraFailure(RuntimeError):
    pass


@dataclass
class VersionScore:
    per_fixture: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.per_fixture.values())


def fixtures_using(fixtures: list[ReplayFixture], skill: SkillName) -> list[ReplayFixture]:
    return [f for f in fixtures if skill in route(f.alert).required]


def run_version(fixture: ReplayFixture, skill: SkillName, version: str, loop_factory, *, workers: int = 3) -> bool:
    """用指定版本的该 Skill 跑一次回放；返回是否通过全部检查。"""
    clock = lambda: datetime.now(timezone.utc)
    store, queue = MemoryRunStore(), MemoryTaskQueue(clock)
    base = SKILL_PROFILES[skill]
    router = lambda _iid, p: replace(p, skill_version=version) if p.name == base.name else p
    orch = IncidentOrchestrator(store, queue, clock=clock, skill_router=router)
    pool = [Worker(f"gate-w{i}", queue=queue, store=store, runtime=ReplayRuntime(fixture),
                   resolver=orch.resolver(loop_factory), priorities=SLOT_PRIORITIES[Severity.P3], clock=clock)
            for i in range(workers)]
    incident_id = orch.open_incident(fixture.alert)
    drive(orch, pool, incident_id)
    errors = " ".join(t.last_error or "" for t in store.tasks_for_incident(incident_id))
    if any(m in errors for m in INFRA_MARKERS):
        raise InfraFailure(f"{fixture.meta.fixture_id}: {errors[:200]}")
    return evaluate_incident(fixture, store, incident_id).passed


def score(fixtures: list[ReplayFixture], skill: SkillName, version: str, runs: int, loop_factory,
          runner: Callable = run_version) -> VersionScore:
    s = VersionScore()
    for f in fixtures:
        s.per_fixture[f.meta.fixture_id] = sum(runner(f, skill, version, loop_factory) for _ in range(runs))
    return s


def decide(dataset: str, baseline: VersionScore, candidate: VersionScore, runs: int) -> GateResult:
    fixtures = tuple(sorted(baseline.per_fixture))
    drops = {k: baseline.per_fixture[k] - candidate.per_fixture.get(k, 0) for k in fixtures}
    if dataset == "holdout":
        passed = candidate.total >= baseline.total
        rule = "候选 ≥ 基线"
    else:
        passed = candidate.total >= baseline.total and max(drops.values(), default=0) <= 1
        rule = "候选 ≥ 基线，且单个样例下降 ≤ 1"
    detail = (f"{rule}；基线 {baseline.total}/{runs * len(fixtures)}，候选 {candidate.total}/{runs * len(fixtures)}；"
              f"逐样例 基线{baseline.per_fixture} 候选{candidate.per_fixture}")
    return GateResult(dataset=dataset, fixtures=fixtures, baseline_pass=baseline.total,
                      candidate_pass=candidate.total, runs=runs, passed=passed, detail=detail[:900])


def run_gate(dataset: str, fixtures: list[ReplayFixture], skill: SkillName, baseline: str, candidate: str,
             runs: int, loop_factory, runner: Callable = run_version) -> GateResult:
    used = fixtures_using(fixtures, skill)
    if not used:
        return GateResult(dataset=dataset, fixtures=(), baseline_pass=0, candidate_pass=0, runs=runs, passed=True,
                          applicable=False, detail=f"{dataset} 中没有路由到 {skill.value} 的样例，门槛不适用")
    return decide(dataset, score(used, skill, baseline, runs, loop_factory, runner),
                  score(used, skill, candidate, runs, loop_factory, runner), runs)
