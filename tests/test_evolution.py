"""Skill 自进化闭环：状态机、四眼审批、离线门槛、防过拟合、灰度路由、影子评测、自动回滚。"""
import json
from collections import Counter
from types import SimpleNamespace

import pytest

from app.contracts.decision import SkillName
from app.contracts.task import TaskKind, TaskStatus
from app.evolution.canary import guard_canary, shadow_compare
from app.evolution.gate import VersionScore, decide, run_gate
from app.evolution.proposer import CandidateRejected, check_candidate, collect_failures
from app.evolution.registry import EvolutionError, GateResult, SkillRegistry, VersionStatus
from app.orchestration import MemoryRunStore, MemoryTaskQueue, ReplayRuntime
from app.orchestration.prompts import SKILL_PROMPTS, system_prompt
from app.orchestration.service import build_service
from app.orchestration.tools import HOST_ALERT_SKILL, profile_for_version
from test_fixture_suite import RuleFollowingAgents
from test_orchestration import FIXTURE
from test_orchestration_service import snapshot

HOST = SkillName.HOST
BASE = SKILL_PROMPTS[HOST]
CAND = BASE + "\n新增规则：结论里写明对照节点与受影响节点的差异。"


@pytest.fixture()
def registry(tmp_path):
    return SkillRegistry(tmp_path / "registry.json")


def gate(dataset, passed=True, applicable=True):
    return GateResult(dataset=dataset, fixtures=("f",), baseline_pass=8, candidate_pass=9 if passed else 6, runs=10,
                      passed=passed, applicable=applicable)


def evaluated(registry):
    v = registry.propose(HOST, CAND, rationale="r", source_failures=("p2-disk/run-03",), proposer="skill-evolver")
    registry.record_gate(v.version, gate("dev"))
    return registry.record_gate(v.version, gate("holdout"))


# ---------------------------------------------------------------- 状态机

def test_seeded_with_code_versions_as_active(registry):
    assert {s: registry.active(s).version for s in SkillName}[HOST] == HOST_ALERT_SKILL.skill_version


def test_full_lifecycle_propose_gate_approve_canary_promote_rollback(registry, tmp_path):
    v = evaluated(registry)
    assert v.version == "host-alert-skill@1.2.0" and v.status is VersionStatus.EVALUATED
    with pytest.raises(EvolutionError, match="提出者"):
        registry.approve(v.version, approver="skill-evolver", roles=frozenset({"skill_owner"}), approve=True, comment="")
    with pytest.raises(EvolutionError, match="需要"):
        registry.approve(v.version, approver="alice", roles=frozenset({"viewer"}), approve=True, comment="")
    registry.approve(v.version, approver="alice", roles=frozenset({"skill_owner"}), approve=True, comment="ok")
    with pytest.raises(EvolutionError, match="1%-50%"):
        registry.start_canary(v.version, percent=100, actor="alice")
    registry.start_canary(v.version, percent=20, actor="alice")
    registry.promote(v.version, actor="alice", reason="灰度健康")
    assert registry.active(HOST).version == v.version
    assert registry.get(HOST_ALERT_SKILL.skill_version).status is VersionStatus.RETIRED
    registry.rollback(v.version, actor="oncall", reason="线上缺口率上升")
    assert registry.active(HOST).version == HOST_ALERT_SKILL.skill_version
    # 注册表文件即审计记录：重新加载后状态和历史都在
    reloaded = SkillRegistry(tmp_path / "registry.json")
    actions = [e.action for e in reloaded.get(v.version).history]
    assert actions == ["propose", "gate_passed:dev", "gate_passed:holdout", "approve", "start_canary", "promote",
                       "rollback"]


def test_failed_gate_rejects_and_blocks_approval(registry):
    v = registry.propose(HOST, CAND, rationale="r", source_failures=(), proposer="bot")
    assert registry.record_gate(v.version, gate("dev", passed=False)).status is VersionStatus.REJECTED
    with pytest.raises(EvolutionError, match="EVALUATED"):
        registry.approve(v.version, approver="alice", roles=frozenset({"skill_owner"}), approve=True, comment="")


def test_both_gates_required_and_one_candidate_in_flight(registry):
    v = registry.propose(HOST, CAND, rationale="r", source_failures=(), proposer="bot")
    assert registry.record_gate(v.version, gate("dev")).status is VersionStatus.CANDIDATE   # 还差留出集
    with pytest.raises(EvolutionError, match="进行中"):
        registry.propose(HOST, CAND + "x", rationale="r", source_failures=(), proposer="bot")


# ---------------------------------------------------------------- 门槛规则

def test_gate_rules():
    s = lambda **kw: VersionScore(dict(kw))
    assert decide("dev", s(a=8, b=9), s(a=9, b=9), 10).passed
    assert not decide("dev", s(a=8, b=9), s(a=10, b=7), 10).passed          # 总数持平但单个样例掉 2
    assert not decide("holdout", s(a=9), s(a=8), 10).passed                   # 留出集不允许任何退步


def test_run_gate_uses_only_fixtures_routed_to_the_skill_and_flags_not_applicable():
    calls = Counter()

    def runner(fixture, skill, version, loop_factory):
        calls[version] += 1
        return True

    result = run_gate("dev", [FIXTURE], HOST, "base", "cand", 2, None, runner=runner)
    assert result.passed and calls == {"base": 2, "cand": 2}
    from app.contracts.replay import iter_fixtures, FIXTURE_ROOT
    problem_only = [f for f in iter_fixtures(FIXTURE_ROOT) if f.meta.fixture_id.startswith("pub-rcaeval-re3ob")]
    na = run_gate("holdout", problem_only, HOST, "base", "cand", 2, None, runner=runner)
    assert na.passed and not na.applicable and "不适用" in na.detail


# ---------------------------------------------------------------- 防过拟合

def test_candidate_leaking_fixture_identifiers_is_rejected():
    with pytest.raises(CandidateRejected, match="专属标识"):
        check_candidate(BASE, BASE + "\n遇到 node-sr-14 时先查日志轮转。")
    with pytest.raises(CandidateRejected, match="角色声明"):
        check_candidate(BASE, "你是一个助手。" + BASE)
    with pytest.raises(CandidateRejected, match="过长"):
        check_candidate(BASE, BASE + "规则" * 2000)
    check_candidate(BASE, CAND)  # 通用规则可以通过


def test_collect_failures_reads_dev_runs_routed_to_the_skill(tmp_path):
    from app.contracts.replay import load_fixture, FIXTURE_ROOT
    disk = load_fixture(FIXTURE_ROOT / "p2-search-node-disk-pressure")
    run = tmp_path / "batch" / "run-01"
    run.mkdir(parents=True)
    run.joinpath("result.json").write_text(json.dumps({
        "incident_id": f"inc-{disk.alert.alert_id}",
        "checks": {"diagnosis": [{"name": "no_forbidden_root_cause", "passed": False, "detail": "hyp_x:met_search_version"},
                                 {"name": "trace_complete", "passed": True, "detail": ""}]}}), encoding="utf-8")
    cases = collect_failures([tmp_path / "batch"], HOST)
    assert [c.fixture_id for c in cases] == ["p2-search-node-disk-pressure"]
    assert collect_failures([tmp_path / "batch"], SkillName.EVENT) == []   # 磁盘样例不路由 Event Skill


# ---------------------------------------------------------------- 编排层：版本解析、灰度路由、影子

def test_registered_candidate_is_resolvable_and_uses_its_prompt(registry):
    v = registry.propose(HOST, CAND, rationale="r", source_failures=(), proposer="bot")
    profile = profile_for_version(v.version)
    assert profile.allowed_tools == HOST_ALERT_SKILL.allowed_tools and profile.budget == HOST_ALERT_SKILL.budget
    assert "新增规则" in system_prompt(profile, TaskKind.SKILL)
    assert "新增规则" not in system_prompt(HOST_ALERT_SKILL, TaskKind.SKILL)


def test_canary_routing_is_deterministic_and_roughly_proportional(registry):
    v = evaluated(registry)
    registry.approve(v.version, approver="alice", roles=frozenset({"oncall_lead"}), approve=True, comment="")
    registry.start_canary(v.version, percent=20, actor="alice")
    picks = [registry.route(f"inc-{i}", HOST_ALERT_SKILL).skill_version for i in range(2000)]
    share = picks.count(v.version) / len(picks)
    assert 0.16 < share < 0.24
    assert registry.route("inc-7", HOST_ALERT_SKILL) == registry.route("inc-7", HOST_ALERT_SKILL)


def test_orchestrator_routes_canary_incidents_to_the_candidate(registry):
    v = evaluated(registry)
    registry.approve(v.version, approver="alice", roles=frozenset({"oncall_lead"}), approve=True, comment="")
    registry.start_canary(v.version, percent=50, actor="alice")
    from datetime import datetime, timezone
    svc = build_service(store=MemoryRunStore(), queue=MemoryTaskQueue(lambda: datetime.now(timezone.utc)), runtime_factory=lambda: ReplayRuntime(FIXTURE),
                        loop_factory=RuleFollowingAgents(FIXTURE), workers=2)
    svc.orchestrator.skill_router = registry.route
    seen = set()
    for i in range(12):
        iid = svc.submit(snapshot(incident_id=100 + i))
        svc.run_until_settled(iid)
        seen |= {t.skill_version for t in svc.store.tasks_for_incident(iid) if t.skill_version.startswith("host-")}
        assert svc.describe(iid)["status"] == "CONCLUDED"
    assert seen == {HOST_ALERT_SKILL.skill_version, v.version}


def test_shadow_replays_recorded_observations_without_touching_production(registry):
    from datetime import datetime, timezone
    svc = build_service(store=MemoryRunStore(), queue=MemoryTaskQueue(lambda: datetime.now(timezone.utc)),
                        runtime_factory=lambda: ReplayRuntime(FIXTURE), loop_factory=RuleFollowingAgents(FIXTURE), workers=2)
    iid = svc.submit(snapshot())
    svc.run_until_settled(iid)
    host_task = next(t for t in svc.store.tasks_for_incident(iid) if t.task_id.endswith("r1:host"))
    before = len(svc.store.tasks_for_incident(iid))
    v = registry.propose(HOST, CAND, rationale="r", source_failures=(), proposer="bot")
    result = shadow_compare(svc.store, host_task.task_id, v.version, RuleFollowingAgents(FIXTURE))
    assert result.candidate_published and result.unrecorded_calls == 0 and result.agrees
    assert len(svc.store.tasks_for_incident(iid)) == before   # 生产存储没有新增任何东西


def _fake_store(rows):
    tasks = [SimpleNamespace(task_id=f"t{i}", incident_id="i", skill_version=v, status=TaskStatus.ARTIFACT_PUBLISHED)
             for i, (v, _) in enumerate(rows)]
    arts = [SimpleNamespace(task_id=f"t{i}", artifact_type="evidence_gap_report" if bad else "host_health")
            for i, (_, bad) in enumerate(rows)]
    return SimpleNamespace(tasks_with_status=lambda _s: tasks, artifacts_for_incident=lambda _i: arts)


def test_canary_guard_rolls_back_a_worse_candidate(registry):
    v = evaluated(registry)
    registry.approve(v.version, approver="alice", roles=frozenset({"oncall_lead"}), approve=True, comment="")
    registry.start_canary(v.version, percent=20, actor="alice")
    base = HOST_ALERT_SKILL.skill_version
    assert guard_canary(registry, _fake_store([(v.version, True)] * 5), HOST) == "INSUFFICIENT"
    healthy = _fake_store([(base, False)] * 30 + [(v.version, False)] * 25)
    assert guard_canary(registry, healthy, HOST) == "HEALTHY"
    worse = _fake_store([(base, False)] * 30 + [(v.version, i < 10) for i in range(25)])
    assert guard_canary(registry, worse, HOST) == "ROLLED_BACK"
    assert registry.get(v.version).status is VersionStatus.ROLLED_BACK and registry.canary(HOST) is None


def test_registry_follows_a_new_code_release(tmp_path):
    import json
    path = tmp_path / "registry.json"
    reg = SkillRegistry(path)
    # 模拟旧注册表：Event 的激活版本还是 1.0.0
    old = reg.active(SkillName.EVENT).model_copy(update={"version": "event-alert-skill@1.0.0"})
    path.write_text(json.dumps({"versions": [json.loads(old.model_dump_json())]}, ensure_ascii=False), encoding="utf-8")
    reloaded = SkillRegistry(path)
    from app.orchestration.tools import EVENT_ALERT_SKILL
    assert reloaded.active(SkillName.EVENT).version == EVENT_ALERT_SKILL.skill_version
    assert reloaded.get("event-alert-skill@1.0.0").status is VersionStatus.RETIRED
