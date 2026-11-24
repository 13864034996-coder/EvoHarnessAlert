"""第 4 步：Coordinator + 多任务编排 + 四类告警 Skill。

所有 Agent 都用 ScriptedLoop 代替模型：这里验证的是编排规则和交接机制，不是诊断能力。
"""
import pytest

from app.contracts import ActionProposal, AlertType, Severity, TaskStatus
from app.contracts.decision import DecisionKind
from app.contracts.task import TaskKind
from app.orchestration import (
    SLOT_PRIORITIES,
    IncidentOrchestrator,
    MemoryTaskQueue,
    ReplayRuntime,
    ScriptedLoop,
    TraceEventType,
    Worker,
    drive,
    evaluate_incident,
    route,
)
from app.orchestration.loop import Decision
from app.orchestration.store import IncidentStatus
from app.orchestration.workflow import FALLBACK_PRODUCER
from test_orchestration import FIXTURE, FakeClock, golden_draft, tool, tools
from test_orchestration_persistence import store  # noqa: F401  复用 memory / sqlite / mysql 三种存储

SERVICE = "groupbuy-order-service"
CHANGE = "chg-20260115-884"


# ---------------------------------------------------------------- 各 Agent 的脚本

def publish_artifact(draft, tokens=(6000, 1200)):
    return Decision(actions=[ActionProposal(type="publish_artifact", reason="证据已足够", artifact_draft=draft)],
                    input_tokens=tokens[0], output_tokens=tokens[1])


def publish_decision(draft, report=None, tokens=(3000, 600)):
    return Decision(actions=[ActionProposal(type="publish_decision", reason="提交决策",
                                            decision_draft=draft, artifact_draft=report)],
                    input_tokens=tokens[0], output_tokens=tokens[1])


def ref(eid, kind):
    return {"evidence_id": eid, "kind": kind}


def skill_task(key, skill=None, goal=None, depends_on=()):
    return {"key": key, "kind": "skill", "skill": skill or key, "goal": goal or f"{key} 首轮取证", "depends_on": list(depends_on)}


def code_task(key="code", goal="核验 InventoryClient 超时与重试的代码变更", depends_on=()):
    return {"key": key, "kind": "evidence", "capability": "code_analysis", "goal": goal, "depends_on": list(depends_on)}


PLAN_ALL = {"kind": "PLAN", "rationale": "按路由规则规划四类 Skill",
            "tasks": [skill_task(s) for s in ("problem", "event", "business", "host")]}
PLAN_PROBLEM_ONLY = {"kind": "PLAN", "rationale": "只看故障本身", "tasks": [skill_task("problem")]}


def conclude(ctx, report=None, accepted=None):
    return publish_decision({
        "kind": "CONCLUDE", "rationale": "多类独立证据一致指向 chg-20260115-884 的超时改动",
        "accepted_artifact_ids": accepted if accepted is not None else [a.artifact_id for a in ctx.input_artifacts],
    }, report=report if report is not None else golden_draft())


def request(*tasks, rationale="需要代码证据确认超时取值的来源"):
    return publish_decision({"kind": "REQUEST_EVIDENCE", "rationale": rationale, "tasks": list(tasks)})


PROBLEM = [
    tools(tool("metrics.query_range", service=SERVICE, metric="http_5xx_ratio"),
          tool("elasticsearch.aggregate_errors", service=SERVICE),
          tool("trace.aggregate_error_path", service=SERVICE),
          tool("metrics.query_dependency", service="inventory-service", endpoint="/reserve"),
          tool("elasticsearch.search_logs", host="prod-gw-03"),
          tool("knowledge.search", service=SERVICE)),
    publish_artifact({
        "artifact_type": "problem_evidence_pack",
        "facts": [
            {"statement": "09:57 起 5xx 比例由 0.3% 升至 42.6%", "evidence_ids": ["met_5xx_rate"]},
            {"statement": "75% 错误日志为 800ms 库存预占超时", "evidence_ids": ["log_cluster_inv_timeout"]},
            {"statement": "失败链路在调用库存预占时于 800ms 被客户端取消", "evidence_ids": ["trace_inv_reserve_path"]},
            {"statement": "库存服务自身指标正常", "evidence_ids": ["dep_inventory_health"]},
            {"statement": "网关 502 全部来自新版本上游", "evidence_ids": ["log_gw_502"]},
        ],
        "hypotheses": [
            {"id": "hyp_client_deadline", "statement": "订单服务调用库存预占的客户端超时过短", "status": "CONFIRMED",
             "confidence": 0.8, "supporting_evidence": ["log_cluster_inv_timeout", "trace_inv_reserve_path"]},
            {"id": "hyp_inventory_degraded", "statement": "库存服务自身性能劣化", "status": "RULED_OUT",
             "confidence": 0.05, "counter_evidence": ["dep_inventory_health"]},
            {"id": "hyp_gateway_fault", "statement": "入口网关 prod-gw-03、prod-gw-07 自身故障导致 502", "status": "RULED_OUT",
             "confidence": 0.03, "counter_evidence": ["log_gw_502"]},
        ],
        "evidence_refs": [ref("met_5xx_rate", "metrics"), ref("log_cluster_inv_timeout", "logs"),
                          ref("trace_inv_reserve_path", "traces"), ref("dep_inventory_health", "dependency"),
                          ref("log_gw_502", "logs"), ref("kb_gb_001_timeout", "knowledge")],
        "confidence": 0.8,
        "gaps": ["尚未确认超时取值变化来自哪次变更"],
        "next_task_proposals": [{"capability": "code_analysis", "goal": "核验 InventoryClient 超时与重试的代码变更"}],
    }),
]
EVENT = [
    tools(tool("deploy.list_recent", service=SERVICE),
          tool("config.diff", change_id=CHANGE),
          tool("metrics.compare_baseline", service=SERVICE, group_by="version"),
          tool("repo.read_diff", change_id=CHANGE, symbol="InventoryClient.reserve")),
    publish_artifact({
        "artifact_type": "event_causality",
        "facts": [
            {"statement": "09:56:40 起分批发布 2026.01.15.3，8/12 个 Pod 已更新", "evidence_ids": ["chg_884_rollout"]},
            {"statement": "该变更没有配置中心改动", "evidence_ids": ["chg_884_no_config"]},
            {"statement": "新版本 Pod 5xx 63.8%，旧版本 0.4%", "evidence_ids": ["met_version_split"]},
            {"statement": "reserve 超时默认值由 2000ms 改为 800ms 并取消重试", "evidence_ids": ["code_inventory_client_diff"]},
        ],
        "hypotheses": [{"id": "hyp_release_causal", "statement": "chg-20260115-884 的超时改动导致新版本 Pod 下单失败",
                        "status": "CONFIRMED", "confidence": 0.85,
                        "supporting_evidence": ["chg_884_rollout", "met_version_split", "code_inventory_client_diff"]}],
        "evidence_refs": [ref("chg_884_rollout", "change"), ref("chg_884_no_config", "change"),
                          ref("met_version_split", "metrics"), ref("code_inventory_client_diff", "code")],
        "confidence": 0.85,
    }),
]
BUSINESS = [
    tools(tool("business.query_funnel", service=SERVICE)),
    publish_artifact({
        "artifact_type": "business_impact",
        "facts": [{"statement": "订单创建成功量下降 42.4%，价格与库存校验环节正常", "evidence_ids": ["biz_order_funnel"]}],
        "evidence_refs": [ref("biz_order_funnel", "business")],
        "confidence": 0.7,
        "gaps": ["37 笔状态未知订单需人工核对是否重复下单"],
    }),
]
HOST = [
    tools(tool("host.read_metrics", host="groupbuy-order-v2-7d4c6f8b9c-k2m7p"), tool("host.read_metrics", host="groupbuy-order-v2-7d4c6f8b9c-r9x4q")),
    publish_artifact({
        "artifact_type": "host_health",
        "facts": [{"statement": "node-gb-17 资源正常，无 OOM 和重启", "evidence_ids": ["host_node_gb17"]}],
        "hypotheses": [{"id": "hyp_node_fault", "statement": "承载异常 Pod 的节点资源故障", "status": "RULED_OUT",
                        "confidence": 0.1, "counter_evidence": ["host_node_gb17"]}],
        "evidence_refs": [ref("host_node_gb17", "host")],
        "confidence": 0.6,
        "gaps": ["node-gb-21 指标查询超时，未完成核验"],
    }),
]
CODE = [
    tools(tool("repo.read_diff", change_id=CHANGE, symbol="InventoryClient.reserve")),
    publish_artifact({
        "artifact_type": "code_causality",
        "facts": [{"statement": "InventoryClient.java:88-106 超时 2000ms -> 800ms，重试 2 -> 0",
                   "evidence_ids": ["code_inventory_client_diff"]}],
        "evidence_refs": [ref("code_inventory_client_diff", "code")],
        "confidence": 0.8,
    }),
]
# Token 取小值：Code Analysis 的输出预算只有 2000，两次各 1200 会先触发预算耗尽（发布缺口报告）而不是校验失败。
BAD_ARTIFACT = [publish_artifact({"artifact_type": "x", "facts": [{"statement": "x", "evidence_ids": ["nope_1"]}],
                                  "evidence_refs": [ref("nope_1", "logs")], "confidence": 0.1}, tokens=(1000, 300))] * 2

BASE_SCRIPTS = {
    "plan": [publish_decision(PLAN_ALL)],
    "r1:problem": PROBLEM, "r1:event": EVENT, "r1:business": BUSINESS, "r1:host": HOST,
    "synthesis:r1": [conclude],
}


class Env:
    def __init__(self, store, scripts=None, workers=3, *, runtime_factory=None, **orchestrator_kwargs):
        self.clock = FakeClock()
        self.store = store
        self.queue = MemoryTaskQueue(self.clock)
        self.orch = IncidentOrchestrator(store, self.queue, clock=self.clock, **orchestrator_kwargs)
        self.scripts = {**BASE_SCRIPTS, **(scripts or {})}
        self.loops = {}
        make_runtime = runtime_factory or (lambda: ReplayRuntime(FIXTURE))
        self.workers = [
            Worker(f"w{i}", queue=self.queue, store=store, runtime=make_runtime(),
                   resolver=self.orch.resolver(self.loop_for), priorities=SLOT_PRIORITIES[Severity.P3], clock=self.clock)
            for i in range(workers)
        ]

    def loop_for(self, task, profile):
        suffix = task.task_id[len(task.incident_id) + 1:]
        loop = ScriptedLoop(list(self.scripts[suffix]))
        self.loops[suffix] = loop
        return loop

    def run(self, alert=FIXTURE.alert):
        incident_id = self.orch.open_incident(alert)
        drive(self.orch, self.workers, incident_id)
        return incident_id

    def tasks(self, incident_id):
        return {t.task_id[len(incident_id) + 1:]: t for t in self.store.tasks_for_incident(incident_id)}

    def kinds(self, incident_id):
        return [d.kind for d in self.store.decisions_for(incident_id)]

    def trace(self, incident_id, suffix):
        return self.store.trace_for(f"{incident_id}:{suffix}")


@pytest.fixture()
def memstore():
    from app.orchestration import MemoryRunStore
    return MemoryRunStore()


# ---------------------------------------------------------------- 路由规则

@pytest.mark.parametrize("alert_type,priority,change,hosts,expected", [
    ("PROBLEM", "P0", True, True, {"problem", "business", "event", "host"}),
    ("PROBLEM", "P0", False, False, {"problem", "business"}),
    ("PROBLEM", "P2", True, True, {"problem", "event"}),
    ("EVENT", "P1", False, False, {"event", "problem", "business"}),
    ("EVENT", "P3", False, True, {"event", "problem"}),
    ("BUSINESS", "P1", True, False, {"business", "problem", "event"}),
    ("HOST", "P0", False, False, {"host", "problem", "business"}),
    ("HOST", "P3", False, True, {"host"}),
])
def test_routing_rules(alert_type, priority, change, hosts, expected):
    alert = FIXTURE.alert.model_copy(update={
        "alert_type": AlertType(alert_type), "priority": Severity(priority),
        "change_ids": FIXTURE.alert.change_ids if change else (),
        "problem_hosts": FIXTURE.alert.problem_hosts if hosts else (),
    })
    assert {s.value for s in route(alert).required} == expected


# ---------------------------------------------------------------- 端到端

def test_p0_incident_end_to_end(store):
    env = Env(store)
    incident_id = env.run()

    report = evaluate_incident(FIXTURE, store, incident_id)
    assert report.passed, report.failed
    assert env.kinds(incident_id) == [DecisionKind.PLAN, DecisionKind.CONCLUDE]
    tasks = env.tasks(incident_id)
    assert set(tasks) == {"plan", "r1:problem", "r1:event", "r1:business", "r1:host", "synthesis:r1"}
    assert {t.status for t in tasks.values()} == {TaskStatus.COMPLETED}
    assert store.get_incident(incident_id).status is IncidentStatus.CONCLUDED

    synth = tasks["synthesis:r1"]
    assert sorted(synth.input_artifact_ids) == sorted(f"art-{incident_id}:r1:{s}" for s in ("problem", "event", "business", "host"))
    # 每个 Skill 只调用了自己白名单里的工具
    for suffix in ("r1:problem", "r1:event", "r1:business", "r1:host"):
        denied = [e for e in env.trace(incident_id, suffix) if e.event is TraceEventType.POLICY_DENIED]
        assert denied == []


def test_open_incident_and_advance_are_idempotent(memstore):
    env = Env(memstore)
    incident_id = env.orch.open_incident(FIXTURE.alert)
    assert env.orch.open_incident(FIXTURE.alert) == incident_id
    assert len(memstore.tasks_for_incident(incident_id)) == 1
    env.workers[0].run_once()          # 只执行规划任务
    first = env.orch.advance(incident_id)
    second = env.orch.advance(incident_id)
    assert len(first.created) == 4 and second.created == []
    assert len(memstore.tasks_for_incident(incident_id)) == 5


# ---------------------------------------------------------------- Coordinator 的边界

def test_plan_missing_required_skill_is_rejected_then_repaired(memstore):
    def repaired(ctx):
        assert ctx.repair_mode and "business" in ctx.feedback and "event" in ctx.feedback
        return publish_decision(PLAN_ALL)

    env = Env(memstore, {"plan": [publish_decision(PLAN_PROBLEM_ONLY), repaired]})
    incident_id = env.run()
    assert evaluate_incident(FIXTURE, memstore, incident_id).passed
    rejected = [e for e in env.trace(incident_id, "plan") if e.event is TraceEventType.ARTIFACT_REJECTED]
    assert len(rejected) == 1 and "必选 Skill" in rejected[0].payload["reason"]


def test_planning_failure_falls_back_to_required_skills(memstore):
    # 规划调用按实测量级给 Token（约 1.2K / 0.6K），否则会先撞上 4K 的规划预算，走不到“修复后仍被拒”
    env = Env(memstore, {"plan": [publish_decision(PLAN_PROBLEM_ONLY, tokens=(1200, 600))] * 2})
    incident_id = env.run()
    decisions = memstore.decisions_for(incident_id)
    assert decisions[0].producer_agent == FALLBACK_PRODUCER
    assert {t.skill for t in decisions[0].tasks} == set(route(FIXTURE.alert).required)
    assert env.tasks(incident_id)["plan"].status is TaskStatus.DEAD_LETTER
    assert evaluate_incident(FIXTURE, memstore, incident_id).passed


def test_coordinator_cannot_call_tools(memstore):
    sneaky = tools(tool("elasticsearch.aggregate_errors", service=SERVICE), tokens=(2000, 100))
    env = Env(memstore, {"plan": [sneaky]})
    incident_id = env.run()
    plan_trace = env.trace(incident_id, "plan")
    denied = [e for e in plan_trace if e.event is TraceEventType.POLICY_DENIED]
    assert denied[0].payload["code"] == "NOT_ALLOWLISTED"
    # 唯一一次模型调用被浪费，规划任务只能发布缺口报告；编排层回退到默认计划
    assert any(e.event is TraceEventType.BUDGET_EXHAUSTED for e in plan_trace)
    assert memstore.decisions_for(incident_id)[0].producer_agent == FALLBACK_PRODUCER
    assert memstore.get_incident(incident_id).status is IncidentStatus.CONCLUDED


def test_coordinator_cannot_publish_plain_artifact(memstore):
    env = Env(memstore, {"plan": [publish_artifact({"artifact_type": "x", "confidence": 0.1, "gaps": ["g"]},
                                                   tokens=(1200, 300)),
                                  publish_decision(PLAN_ALL, tokens=(1200, 600))]})
    incident_id = env.run()
    rejected = [e for e in env.trace(incident_id, "plan") if e.event is TraceEventType.ARTIFACT_REJECTED]
    assert "只能发布决策" in rejected[0].payload["reason"]
    assert memstore.get_incident(incident_id).status is IncidentStatus.CONCLUDED


def test_skill_agent_cannot_publish_decision(memstore):
    env = Env(memstore, {"r1:host": [publish_decision(PLAN_ALL)] * 2})
    incident_id = env.run()
    host = env.tasks(incident_id)["r1:host"]
    assert host.status is TaskStatus.DEAD_LETTER and "只有 Coordinator" in host.last_error
    # Host 失败不阻塞收敛，汇总时只是少了一份 Artifact
    assert memstore.get_incident(incident_id).status is IncidentStatus.CONCLUDED
    assert f"art-{incident_id}:r1:host" not in env.tasks(incident_id)["synthesis:r1"].input_artifact_ids


def test_fan_out_limit(memstore):
    too_many = dict(PLAN_ALL, tasks=PLAN_ALL["tasks"] + [code_task()])
    env = Env(memstore, {"plan": [publish_decision(too_many), publish_decision(PLAN_ALL)]})
    incident_id = env.run()
    reason = next(e for e in env.trace(incident_id, "plan") if e.event is TraceEventType.ARTIFACT_REJECTED).payload["reason"]
    assert "超过 P0 上限 4" in reason


@pytest.mark.parametrize("bad_conclusion,needle", [
    (lambda ctx: conclude(ctx, report=golden_draft(evidence_refs=[ref("ev_from_elsewhere", "logs")],
                                                  facts=[{"statement": "x", "evidence_ids": ["ev_from_elsewhere"]}],
                                                  hypotheses=[])), "上游也未登记"),
    (lambda ctx: conclude(ctx, accepted=["art-other-incident"]), "不在输入中"),
    (lambda ctx: publish_decision({"kind": "CONCLUDE", "rationale": "r",
                                   "accepted_artifact_ids": [ctx.input_artifacts[0].artifact_id]}),
     "缺少最终报告：同一个 publish_decision 动作里必须同时提供 decision_draft 和 artifact_draft"),
    (lambda ctx: publish_decision(PLAN_ALL), "不能产出 PLAN"),
])
def test_synthesis_cannot_fabricate(memstore, bad_conclusion, needle):
    env = Env(memstore, {"synthesis:r1": [bad_conclusion, conclude]})
    incident_id = env.run()
    rejected = [e for e in env.trace(incident_id, "synthesis:r1") if e.event is TraceEventType.ARTIFACT_REJECTED]
    assert needle in rejected[0].payload["reason"]
    assert evaluate_incident(FIXTURE, memstore, incident_id).passed


# ---------------------------------------------------------------- 追加取证轮

def test_request_evidence_round_then_conclude(store):
    env = Env(store, {"synthesis:r1": [lambda ctx: request(code_task())], "r2:code": CODE, "synthesis:r2": [conclude]})
    incident_id = env.run()
    assert env.kinds(incident_id) == [DecisionKind.PLAN, DecisionKind.REQUEST_EVIDENCE, DecisionKind.CONCLUDE]
    tasks = env.tasks(incident_id)
    assert tasks["r2:code"].kind is TaskKind.EVIDENCE and tasks["r2:code"].stage.value == "dynamic_evidence_collection"
    assert tasks["r2:code"].input_artifact_ids == tasks["synthesis:r1"].input_artifact_ids
    assert f"art-{incident_id}:r2:code" in tasks["synthesis:r2"].input_artifact_ids
    report = evaluate_incident(FIXTURE, store, incident_id)
    assert report.passed, report.failed


def test_request_exceeding_incident_budget_is_rejected(memstore):
    greedy = [code_task(f"code{i}", goal=f"代码核验方向 {i}") for i in range(5)]

    def repaired(ctx):
        assert "超出 Incident Token 预算" in ctx.feedback
        return conclude(ctx)

    env = Env(memstore, {"synthesis:r1": [lambda ctx: request(*greedy), repaired]})
    incident_id = env.run()
    assert env.kinds(incident_id) == [DecisionKind.PLAN, DecisionKind.CONCLUDE]
    assert evaluate_incident(FIXTURE, memstore, incident_id).passed


def test_duplicate_request_is_rejected(memstore):
    dup = skill_task("problem_again", "problem", goal="problem 首轮取证")

    def repaired(ctx):
        assert "重复" in ctx.feedback
        return conclude(ctx)

    env = Env(memstore, {"synthesis:r1": [lambda ctx: request(dup), repaired]})
    incident_id = env.run()
    assert memstore.get_incident(incident_id).status is IncidentStatus.CONCLUDED


def test_coordinator_run_limit_forces_conclude_or_escalate(memstore):
    def third_request(ctx):
        return request(code_task("code2", goal="再核验一次"))

    def give_up(ctx):
        assert "Coordinator 已运行 3 次" in ctx.feedback
        return publish_decision({"kind": "ESCALATE", "rationale": "证据已无法在预算内进一步收敛"})

    env = Env(memstore, {"synthesis:r1": [lambda ctx: request(code_task())], "r2:code": CODE,
                         "synthesis:r2": [third_request, give_up]})
    incident_id = env.run()
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "无法在预算内" in incident.status_reason
    checks = {c.name: c for c in evaluate_incident(FIXTURE, memstore, incident_id).checks}
    assert checks["coordinator_runs_within_limit"].passed and checks["coordinator_runs_within_limit"].detail == "3/3"


def test_dependencies_block_until_upstream_publishes(memstore):
    followup = skill_task("followup", "host", goal="结合代码证据复核异常实例", depends_on=["code"])
    seen = {}

    def followup_script(ctx):
        seen["inputs"] = [a.artifact_id for a in ctx.input_artifacts]
        return publish_artifact({"artifact_type": "problem_followup", "confidence": 0.5, "gaps": ["无新增证据"]})

    env = Env(memstore, {"synthesis:r1": [lambda ctx: request(code_task(), followup)], "r2:code": CODE,
                         "r2:followup": [followup_script], "synthesis:r2": [conclude]})
    incident_id = env.orch.open_incident(FIXTURE.alert)
    for _ in range(3):  # 推进到第二轮任务刚创建
        env.orch.advance(incident_id)
        for w in env.workers:
            while w.run_once() and "r2:code" not in env.tasks(incident_id):
                pass
        env.orch.advance(incident_id)
        if "r2:code" in env.tasks(incident_id):
            break
    assert env.tasks(incident_id)["r2:followup"].status is TaskStatus.BLOCKED

    drive(env.orch, env.workers, incident_id)
    assert f"art-{incident_id}:r2:code" in seen["inputs"]
    assert memstore.get_incident(incident_id).status is IncidentStatus.CONCLUDED


def test_failed_dependency_cancels_dependents(memstore):
    followup = skill_task("followup", "host", goal="结合代码证据复核异常实例", depends_on=["code"])
    env = Env(memstore, {"synthesis:r1": [lambda ctx: request(code_task(), followup)], "r2:code": BAD_ARTIFACT,
                         "synthesis:r2": [conclude]})
    incident_id = env.run()
    tasks = env.tasks(incident_id)
    assert tasks["r2:code"].status is TaskStatus.DEAD_LETTER
    assert tasks["r2:followup"].status is TaskStatus.CANCELLED
    assert memstore.get_incident(incident_id).status is IncidentStatus.CONCLUDED


def test_escalation_cancels_open_work(memstore):
    env = Env(memstore, {"synthesis:r1": [lambda ctx: publish_decision(
        {"kind": "ESCALATE", "rationale": "版本对照与业务漏斗结论矛盾", "conflicts": ["业务侧显示价格校验也有异常"]})]})
    incident_id = env.run()
    assert memstore.get_incident(incident_id).status is IncidentStatus.ESCALATED
    assert all(t.status is not TaskStatus.READY for t in memstore.tasks_for_incident(incident_id))


def test_all_skills_failing_escalates(memstore):
    env = Env(memstore, {f"r1:{s}": BAD_ARTIFACT for s in ("problem", "event", "business", "host")})
    incident_id = env.run()
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "没有可汇总" in incident.status_reason
