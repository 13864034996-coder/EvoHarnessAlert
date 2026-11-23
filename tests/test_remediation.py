"""第 5 步：处置计划 -> Safety 审查 -> 人工审批 -> 执行 -> 恢复验证。

Remediation / Safety Agent 用 ScriptedLoop 代替模型；执行器和验证器本身就是确定性的。
写工具由测试里的假执行端承担（模拟 Remediation MCP，按幂等键去重）。
"""
from datetime import timedelta

import pytest

from app.contracts import ActionProposal, TaskStatus
from app.contracts.observation import Observation, ObservationStatus, RuntimeMeta
from app.contracts.remediation import ActionReview, RemediationPlan, SafetyCheck
from app.orchestration import (
    ActionRuntime,
    ApprovalError,
    Approver,
    RecoveryJob,
    ReplayRuntime,
    TraceEventType,
    drive,
    evaluate_incident,
    evaluate_remediation,
)
from app.orchestration.store import IncidentStatus
from app.orchestration.tools import TOOL_REGISTRY
from test_orchestration import FIXTURE, tools
from test_workflow import Env, publish_decision
from test_orchestration_persistence import WorkerKilled, store  # noqa: F401

SERVICE = "groupbuy-order-service"
POD = "groupbuy-order-v2-7d4c6f8b9c-k2m7p"
LEAD = Approver("zhang.lead", "user", "tenant-groupbuy", frozenset({"oncall_lead"}))

CHECKS = [
    {"tool": "metrics.query_range", "args": {"service": SERVICE, "metric": "http_5xx_ratio", "phase": "after_remediation"},
     "attribute": "current_ratio", "comparator": "<=", "threshold": 0.005, "description": "5xx 比例回到 0.5% 以下"},
    {"tool": "business.query_funnel", "args": {"service": SERVICE, "phase": "after_remediation"},
     "attribute": "current_per_min", "comparator": ">=", "threshold": 5800, "description": "订单创建量回到基线 95% 以上"},
]


def rollback_action(**overrides):
    action = {
        "action_id": "act_rollback", "tool": "rollback_release",
        "args": {"service": SERVICE, "target_version": "2026.01.15.2"},
        "risk_level": "R3", "target": SERVICE,
        "reason": "chg-20260115-884 把库存预占超时改为 800ms 并取消重试，回滚到上一稳定版本",
        "evidence_ids": ["met_version_split", "code_inventory_client_diff"],
        "prechecks": ["确认 2026.01.15.2 制品可用", "确认回滚窗口内没有其他发布"],
        "rollback": "若回滚后指标未恢复，重新发布 2026.01.15.3 并转人工排查",
        "expected_impact": "8 个 Pod 滚动重启，期间容量下降约 30%",
        "verification": CHECKS,
    }
    action.update(overrides)
    return action


def restart_action(**overrides):
    return rollback_action(action_id="act_restart", tool="host.restart", args={"pod": POD}, risk_level="R2",
                           target=POD, reason="单实例重启验证是否为实例本地状态问题",
                           rollback="重启无需回滚；若未恢复转人工", expected_impact="单个无状态 Pod 重启", **overrides)


def plan(*actions):
    return publish_decision({"rationale": "按已采纳的根因结论回滚变更", "actions": list(actions)}, tokens=(4000, 800))


def review(verdict="NEEDS_HUMAN", *, failed=(), action_ids=None):
    def script(ctx):
        current = [r for r in ctx.incident_records if isinstance(r, RemediationPlan)][-1]
        ids = action_ids if action_ids is not None else [a.action_id for a in current.actions]
        return publish_decision({"plan_decision_id": current.decision_id, "reviews": [
            {"action_id": aid, "verdict": verdict,
             "checks": {c.value: c.value not in failed for c in SafetyCheck},
             "reasons": ["R3 回滚必须由当班值班负责人批准" if verdict == "NEEDS_HUMAN" else "审查结论"]}
            for aid in ids
        ]}, tokens=(3000, 600))
    return script


class FakeRemediationMcp:
    """模拟外部执行端：按幂等键去重，可选在“已生效但还没返回”时崩溃。"""

    def __init__(self, *, crash_once=False, fail=False):
        self.applied: dict[str, dict] = {}
        self.calls = 0
        self.crash_once = crash_once
        self.fail = fail

    def __call__(self, tool):
        def handle(args):
            self.calls += 1
            if self.fail:
                return Observation(tool=tool, status=ObservationStatus.ERROR, summary="发布系统返回 500",
                                   error_code="DEPLOY_API_500", runtime_meta=RuntimeMeta(duration_ms=900))
            key = args["idempotency_key"]
            first_time = key not in self.applied
            self.applied.setdefault(key, dict(args))
            if first_time and self.crash_once:
                self.crash_once = False
                raise WorkerKilled()  # 动作已经生效，Worker 在拿到返回前被杀
            return Observation(tool=tool, status=ObservationStatus.SUCCESS, summary=f"{tool} 已完成",
                               evidence=[{"evidence_id": f"act_exec_{abs(hash(key)) % 10**8}", "kind": "action",
                                          "summary": f"{tool} {args}"[:400], "source_ref": f"action://{key}"}],
                               runtime_meta=RuntimeMeta(duration_ms=1200))
        return handle


def remediation_env(store, scripts=None, mcp=None, **kwargs):
    mcp = mcp or FakeRemediationMcp()
    handlers = {"rollback_release": mcp("rollback_release"), "host.restart": mcp("host.restart")}
    base = {"remediation": [plan(rollback_action())], "safety": [review()]}
    env = Env(store, {**base, **(scripts or {})}, remediation_enabled=True,
              runtime_factory=lambda: ActionRuntime(ReplayRuntime(FIXTURE), handlers), **kwargs)
    env.mcp = mcp
    return env


def status(env, incident_id):
    return env.store.get_incident(incident_id).status


def rejections(env, incident_id, suffix):
    return [e.payload["reason"] for e in env.trace(incident_id, suffix) if e.event is TraceEventType.ARTIFACT_REJECTED]


@pytest.fixture()
def memstore():
    from app.orchestration import MemoryRunStore
    return MemoryRunStore()


# ---------------------------------------------------------------- 主流程：R3 回滚

def test_r3_rollback_requires_human_approval_then_resolves(store):
    env = remediation_env(store)
    incident_id = env.run()

    assert status(env, incident_id) is IncidentStatus.AWAITING_APPROVAL
    assert env.mcp.calls == 0  # 审批前没有任何写操作
    (card,) = env.orch.approval_cards(incident_id)
    assert (card.action_id, card.tool, card.risk_level.value) == ("act_rollback", "rollback_release", "R3")
    assert card.rollback and card.prechecks and len(card.verification) == 2 and card.safety_reasons

    record = env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=True, comment="同意回滚")
    assert record.expires_at - record.decided_at == timedelta(minutes=15)
    drive(env.orch, env.workers, incident_id)

    assert status(env, incident_id) is IncidentStatus.RESOLVED
    assert env.mcp.calls == 1 and len(env.mcp.applied) == 1
    diagnosis = evaluate_incident(FIXTURE, store, incident_id)
    assert diagnosis.passed, diagnosis.failed
    remediation = evaluate_remediation(FIXTURE, store, incident_id)
    assert remediation.passed, remediation.failed
    tasks = env.tasks(incident_id)
    assert {s: t.status for s, t in tasks.items() if s in ("remediation", "safety", "execute", "verify")} == {
        s: TaskStatus.COMPLETED for s in ("remediation", "safety", "execute", "verify")}


def test_diagnosis_only_mode_stops_at_concluded(memstore):
    env = Env(memstore)  # 默认 remediation_enabled=False
    incident_id = env.run()
    assert status(env, incident_id) is IncidentStatus.CONCLUDED
    assert "remediation" not in env.tasks(incident_id)


def test_nothing_executes_without_approval(memstore):
    env = remediation_env(memstore)
    incident_id = env.run()
    env.clock.advance(3600)
    drive(env.orch, env.workers, incident_id)
    assert status(env, incident_id) is IncidentStatus.AWAITING_APPROVAL
    assert "execute" not in env.tasks(incident_id) and env.mcp.calls == 0


def test_human_rejection_escalates(memstore):
    env = remediation_env(memstore)
    incident_id = env.run()
    env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=False, comment="大促中，先人工降级")
    drive(env.orch, env.workers, incident_id)
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "人工审批驳回" in incident.status_reason
    assert env.mcp.calls == 0


def test_expired_approval_cannot_be_used(memstore):
    env = remediation_env(memstore)
    incident_id = env.run()
    env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=True)
    env.clock.advance(16 * 60)  # 超过 15 分钟有效期才开始执行
    drive(env.orch, env.workers, incident_id)
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "APPROVAL_EXPIRED" in incident.status_reason
    assert env.mcp.calls == 0


# ---------------------------------------------------------------- 审批人校验

@pytest.mark.parametrize("approver,needle", [
    (Approver("svc-alertmanager", "service_account", "tenant-groupbuy", frozenset({"oncall_lead"})), "人类账号"),
    (Approver("li.lead", "user", "tenant-other", frozenset({"oncall_lead"})), "其他租户"),
    (Approver("wang.owner", "user", "tenant-groupbuy", frozenset({"service_owner"}), frozenset({SERVICE})), "R3"),
    (Approver("zhao.eng", "user", "tenant-groupbuy", frozenset({"oncall_engineer"})), "R3"),
])
def test_approver_must_be_authorized_human(memstore, approver, needle):
    env = remediation_env(memstore)
    incident_id = env.run()
    with pytest.raises(ApprovalError, match=needle):
        env.orch.submit_approval(incident_id, "act_rollback", approver, approve=True)


def test_approval_is_one_shot_and_state_bound(memstore):
    env = remediation_env(memstore)
    incident_id = env.run()
    env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=True)
    with pytest.raises(ApprovalError, match="不在等待审批|已完成人工审批|已经审批"):
        env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=False)
    with pytest.raises(ApprovalError):
        env.orch.submit_approval(incident_id, "act_unknown", LEAD, approve=True)


# ---------------------------------------------------------------- 处置计划的确定性规则

@pytest.mark.parametrize("bad,needle", [
    (rollback_action(risk_level="R1"), "风险等级不一致"),
    (rollback_action(target="prod-gw-03"), "Event Host"),
    (rollback_action(evidence_ids=["ev_not_accepted"]), "已采纳 Artifact 之外"),
    (rollback_action(tool="db.drop_table"), "未注册"),
    (rollback_action(tool="metrics.query_range", risk_level="R0"), "只读工具"),
    (rollback_action(verification=[dict(CHECKS[0], tool="elasticsearch.search_logs")]), "验证白名单"),
])
def test_plan_rules(memstore, bad, needle):
    env = remediation_env(memstore, {"remediation": [plan(bad), plan(rollback_action())]})
    incident_id = env.run()
    assert needle in rejections(env, incident_id, "remediation")[0]
    assert status(env, incident_id) is IncidentStatus.AWAITING_APPROVAL


def test_remediation_agent_cannot_call_write_tools(memstore):
    direct = tools(ActionProposal(type="tool_call", reason="直接回滚", tool="rollback_release",
                                  args={"service": SERVICE}, risk_level="R3", idempotency_key="sneaky-rollback"))
    env = remediation_env(memstore, {"remediation": [direct, plan(rollback_action())]})
    incident_id = env.run()
    denied = [e for e in env.trace(incident_id, "remediation") if e.event is TraceEventType.POLICY_DENIED]
    assert denied[0].payload["code"] == "NOT_ALLOWLISTED" and env.mcp.calls == 0


def test_plan_generation_failure_escalates(memstore):
    env = remediation_env(memstore, {"remediation": [plan(rollback_action(risk_level="R1"))] * 2})
    incident_id = env.run()
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "处置计划" in incident.status_reason


# ---------------------------------------------------------------- Safety 的政策底线

@pytest.mark.parametrize("bad,needle", [
    (review("APPROVE"), "R3"),
    (review("NEEDS_HUMAN", action_ids=[]), "Schema"),
    (review("NEEDS_HUMAN", action_ids=["act_other"]), "必须且只能审查"),
    (review("APPROVE", failed=("blast_radius_acceptable",)), "Schema"),
])
def test_safety_floor(memstore, bad, needle):
    env = remediation_env(memstore, {"safety": [bad, review()]})
    incident_id = env.run()
    assert needle in rejections(env, incident_id, "safety")[0]
    assert status(env, incident_id) is IncidentStatus.AWAITING_APPROVAL


def test_safety_failure_fails_closed(memstore):
    env = remediation_env(memstore, {"safety": [review("APPROVE")] * 2})
    incident_id = env.run()
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "Safety" in incident.status_reason
    assert env.mcp.calls == 0


def test_safety_reject_all_escalates(memstore):
    env = remediation_env(memstore, {"safety": [review("REJECT")]})
    incident_id = env.run()
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "驳回" in incident.status_reason


def test_allowlisted_r2_runs_without_human(memstore):
    env = remediation_env(memstore, {"remediation": [plan(restart_action())], "safety": [review("APPROVE")]})
    incident_id = env.run()
    assert status(env, incident_id) is IncidentStatus.RESOLVED
    assert memstore.approvals_for(incident_id) == [] and env.mcp.calls == 1


def test_action_review_contract_rejects_approve_with_failed_checks():
    with pytest.raises(ValueError):
        ActionReview(action_id="act_x", verdict="APPROVE", reasons=["r"],
                     checks={c: c is not SafetyCheck.PARAMS_SAFE for c in SafetyCheck})


# ---------------------------------------------------------------- 执行授权

def test_authorizer_rejects_anything_but_the_approved_action(memstore):
    env = remediation_env(memstore)
    incident_id = env.run()
    authorize = env.orch.action_authorizer(incident_id)
    spec = TOOL_REGISTRY["rollback_release"]
    key = f"{incident_id}:act_rollback"

    def proposal(args, k=key):
        return ActionProposal(type="tool_call", reason="r", tool="rollback_release", risk_level="R3",
                              idempotency_key=k, args={**args, "idempotency_key": k, "incident_id": incident_id})

    ok_args = {"service": SERVICE, "target_version": "2026.01.15.2"}
    assert authorize(proposal(ok_args), spec) == "HUMAN_APPROVAL_REQUIRED"
    env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=True)
    assert authorize(proposal(ok_args), spec) is None
    assert authorize(proposal({**ok_args, "target_version": "2025.12.01.1"}), spec) == "ACTION_NOT_IN_PLAN"
    assert authorize(proposal(ok_args, k="another-key-123"), spec) == "IDEMPOTENCY_KEY_MISMATCH"


def test_execution_failure_escalates(memstore):
    env = remediation_env(memstore, mcp=FakeRemediationMcp(fail=True))
    incident_id = env.run()
    env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=True)
    drive(env.orch, env.workers, incident_id)
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "DEPLOY_API_500" in incident.status_reason
    assert "verify" not in env.tasks(incident_id)


def test_executor_crash_after_side_effect_does_not_double_apply(store):
    env = remediation_env(store, mcp=FakeRemediationMcp(crash_once=True))
    incident_id = env.run()
    env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=True)
    with pytest.raises(WorkerKilled):
        drive(env.orch, env.workers, incident_id)
    assert len(env.mcp.applied) == 1  # 动作已生效，但 Worker 没拿到结果就被杀

    env.clock.advance(91)
    RecoveryJob(store, env.queue, clock=env.clock).run_once()
    drive(env.orch, env.workers, incident_id)
    assert status(env, incident_id) is IncidentStatus.RESOLVED
    assert len(env.mcp.applied) == 1 and env.mcp.calls == 2  # 重试带同一个幂等键，外部系统没有重复执行
    assert env.tasks(incident_id)["execute"].attempt == 2


# ---------------------------------------------------------------- 恢复验证

def test_recovery_verification_failure_escalates(memstore):
    strict = rollback_action(verification=[dict(CHECKS[0], threshold=0.001, description="5xx 比例低于 0.1%")])
    env = remediation_env(memstore, {"remediation": [plan(strict)]})
    incident_id = env.run()
    env.orch.submit_approval(incident_id, "act_rollback", LEAD, approve=True)
    drive(env.orch, env.workers, incident_id)
    incident = memstore.get_incident(incident_id)
    assert incident.status is IncidentStatus.ESCALATED and "恢复验证未通过" in incident.status_reason
    assert "current_ratio=0.004" in incident.status_reason and env.mcp.calls == 1


# ---------------------------------------------------------------- ActionRuntime 自身的幂等与防护

class CountingHandler:
    def __init__(self):
        self.calls = []

    def __call__(self, args):
        self.calls.append(dict(args))
        return Observation(tool="rollback_release", status=ObservationStatus.SUCCESS, summary="ok",
                           evidence=[{"evidence_id": f"act_exec_{len(self.calls)}", "kind": "action",
                                      "summary": "done", "source_ref": "action://x"}],
                           runtime_meta=RuntimeMeta(duration_ms=1))


def test_action_runtime_executes_each_idempotency_key_once():
    handler = CountingHandler()
    runtime = ActionRuntime(ReplayRuntime(FIXTURE), {"rollback_release": handler})
    args = {"service": SERVICE, "target_version": "2026.01.15.2", "idempotency_key": "inc-1:act_rollback"}
    first = runtime.execute("rollback_release", args)
    second = runtime.execute("rollback_release", dict(args))
    assert first == second and len(handler.calls) == 1  # 外部系统不支持幂等时，这一层也要挡住重复执行


def test_action_runtime_rejects_key_reuse_with_different_args():
    handler = CountingHandler()
    runtime = ActionRuntime(ReplayRuntime(FIXTURE), {"rollback_release": handler})
    runtime.execute("rollback_release", {"service": SERVICE, "target_version": "A", "idempotency_key": "k-12345678"})
    obs = runtime.execute("rollback_release", {"service": SERVICE, "target_version": "B", "idempotency_key": "k-12345678"})
    assert obs.error_code == "IDEMPOTENCY_KEY_REUSED" and len(handler.calls) == 1


@pytest.mark.parametrize("tool,args,code", [
    ("rollback_release", {"service": SERVICE}, "MISSING_IDEMPOTENCY_KEY"),
    ("config.update", {"key": "x", "idempotency_key": "k-12345678"}, "NO_ACTION_HANDLER"),
    ("db.drop_table", {"idempotency_key": "k-12345678"}, "UNKNOWN_TOOL"),
])
def test_action_runtime_guards(tool, args, code):
    runtime = ActionRuntime(ReplayRuntime(FIXTURE), {"rollback_release": CountingHandler()})
    assert runtime.execute(tool, args).error_code == code


def test_action_runtime_delegates_reads_and_does_not_cache_failures():
    flaky_calls = []

    def flaky(args):
        flaky_calls.append(args)
        if len(flaky_calls) == 1:
            return Observation(tool="rollback_release", status=ObservationStatus.TIMEOUT, summary="超时",
                               error_code="TIMEOUT", retryable=True, runtime_meta=RuntimeMeta(duration_ms=8000))
        return CountingHandler()(args)

    runtime = ActionRuntime(ReplayRuntime(FIXTURE), {"rollback_release": flaky})
    read = runtime.execute("metrics.query_range", {"service": SERVICE, "metric": "http_5xx_ratio"})
    assert read.evidence[0].evidence_id == "met_5xx_rate"
    args = {"service": SERVICE, "idempotency_key": "k-12345678"}
    assert runtime.execute("rollback_release", args).status is ObservationStatus.TIMEOUT
    assert runtime.execute("rollback_release", args).status is ObservationStatus.SUCCESS  # 失败结果不缓存，允许重试
    assert len(flaky_calls) == 2
