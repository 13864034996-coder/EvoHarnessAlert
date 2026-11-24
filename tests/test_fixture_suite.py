"""冻结样例集的离线自检：每个样例都必须能被“按规则行事的脚本 Agent”解出来。

脚本 Agent 不做任何判断：规划只取路由规则的必选 Skill；每个 Skill 调用自己白名单内的全部冻结工具，
把看到的证据原样发布；汇总直接提交样例的参考答案。如果这样都过不了评测，说明样例本身
（证据可达性、预算、并发上限、评测规则）有问题，而不是模型的问题——在花钱跑真实模型之前先排除。
"""
import pytest

from app.contracts import ActionProposal
from app.contracts.replay import FIXTURE_ROOT, iter_fixtures
from app.orchestration import (
    SLOT_PRIORITIES,
    IncidentOrchestrator,
    MemoryRunStore,
    MemoryTaskQueue,
    ReplayRuntime,
    ScriptedLoop,
    Worker,
    drive,
    evaluate_incident,
    route,
)
from app.orchestration.harness import HARNESS_OWNED_FIELDS
from app.orchestration.loop import Decision
from app.contracts import Severity
from test_orchestration import FakeClock

FIXTURES = iter_fixtures(FIXTURE_ROOT)


def _decide(*actions, tokens=(2000, 400)):
    return Decision(actions=actions, input_tokens=tokens[0], output_tokens=tokens[1])


class RuleFollowingAgents:
    """按任务后缀给出脚本 Loop；所有内容都由样例和路由规则机械生成。"""

    def __init__(self, fixture):
        self.fixture = fixture

    def __call__(self, task, profile):
        suffix = task.task_id[len(task.incident_id) + 1:]
        if suffix == "plan":
            steps = [self._plan()]
        elif suffix.startswith("synthesis"):
            steps = [self._conclude]
        else:
            steps = [self._collect(profile), self._publish_observed]
        return ScriptedLoop(steps)

    def _plan(self):
        skills = sorted(s.value for s in route(self.fixture.alert).required)
        draft = {"kind": "PLAN", "rationale": "按路由规则规划必选 Skill",
                 "tasks": [{"key": s, "kind": "skill", "skill": s, "goal": f"{s} 首轮取证", "depends_on": []}
                           for s in skills]}
        return _decide(ActionProposal(type="publish_decision", reason="规划", decision_draft=draft))

    def _collect(self, profile):
        # 先取参考答案要引用的证据：这里证明的是“预算内存在一条解法”，不是模拟模型怎么找
        golden = {ref.evidence_id for ref in self.fixture.expected.golden_artifact.evidence_refs}
        usable = [r for r in self.fixture.tool_responses if r.request.tool in profile.allowed_tools]
        usable.sort(key=lambda r: not any(e.evidence_id in golden for e in r.observation.evidence))
        calls = [ActionProposal(type="tool_call", reason="取证", tool=r.request.tool, args=dict(r.request.args))
                 for r in usable]
        return _decide(*calls[:profile.budget.tool_calls])

    @staticmethod
    def _publish_observed(ctx):
        refs = [{"evidence_id": e.evidence_id, "kind": e.kind.value} for e in ctx.evidence]
        draft = {"artifact_type": "evidence_pack", "confidence": 0.5,
                 "facts": [{"statement": e.summary[:200], "evidence_ids": [e.evidence_id]} for e in ctx.evidence],
                 "evidence_refs": refs, "gaps": [] if refs else ["没有取到证据"]}
        return _decide(ActionProposal(type="publish_artifact", reason="发布", artifact_draft=draft))

    def _conclude(self, ctx):
        golden = self.fixture.expected.golden_artifact.model_dump(mode="json", exclude=HARNESS_OWNED_FIELDS)
        decision = {"kind": "CONCLUDE", "rationale": "采纳参考答案",
                    "accepted_artifact_ids": [a.artifact_id for a in ctx.input_artifacts]}
        return _decide(ActionProposal(type="publish_decision", reason="汇总", decision_draft=decision,
                                      artifact_draft=golden))


def run_rule_following(fixture):
    clock, store = FakeClock(), MemoryRunStore()
    queue = MemoryTaskQueue(clock)
    orch = IncidentOrchestrator(store, queue, clock=clock)
    agents = RuleFollowingAgents(fixture)
    workers = [Worker(f"w{i}", queue=queue, store=store, runtime=ReplayRuntime(fixture),
                      resolver=orch.resolver(agents), priorities=SLOT_PRIORITIES[Severity.P3], clock=clock)
               for i in range(3)]
    incident_id = orch.open_incident(fixture.alert)
    drive(orch, workers, incident_id)
    return store, incident_id


@pytest.mark.parametrize("fixture", FIXTURES, ids=[f.meta.fixture_id for f in FIXTURES])
def test_fixture_is_solvable_by_rule_following_agents(fixture):
    store, incident_id = run_rule_following(fixture)
    report = evaluate_incident(fixture, store, incident_id)
    # 规划必须由 Coordinator 自己通过校验，不能靠兜底计划蒙混过关
    plan = next(d for d in store.decisions_for(incident_id) if d.kind.value == "PLAN")
    assert plan.producer_agent == "coordinator", f"规划被拒、走了兜底计划：{store.trace_for(f'{incident_id}:plan')[-3:]}"
    assert report.passed, [(c.name, c.detail) for c in report.failed]


@pytest.mark.parametrize("fixture", FIXTURES, ids=[f.meta.fixture_id for f in FIXTURES])
def test_golden_evidence_is_reachable_by_required_skills(fixture):
    """参考答案引用的每条证据，都必须能由必选 Skill 白名单内的工具取到。"""
    from app.orchestration.tools import SKILL_PROFILES
    allowed = set().union(*(SKILL_PROFILES[s].allowed_tools for s in route(fixture.alert).required))
    reachable = {e.evidence_id for r in fixture.tool_responses if r.request.tool in allowed
                 for e in r.observation.evidence}
    cited = {ref.evidence_id for ref in fixture.expected.golden_artifact.evidence_refs}
    assert cited <= reachable, sorted(cited - reachable)
