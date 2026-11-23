"""第 2 步：Harness + Agent Loop + 只读回放 Runtime，用冻结 P0 样例端到端回放。"""
from datetime import datetime, timedelta, timezone

import pytest

from app.contracts import ActionProposal, TaskBudget, TaskStatus, load_fixture
from app.contracts.observation import ObservationStatus
from app.contracts.replay import FIXTURE_ROOT
from app.orchestration import (
    PROBLEM_ALERT_SKILL,
    AgentHarness,
    AgentProfile,
    Decision,
    OutcomeStatus,
    ReplayRuntime,
    ScriptedLoop,
    TraceEventType,
    evaluate,
    run_fixture,
    task_for_fixture,
)
from app.orchestration.evaluation import P0_PROBLEM_BUDGET
from app.orchestration.harness import HARNESS_OWNED_FIELDS
from app.orchestration.store import CheckpointEvent

FIXTURE = load_fixture(FIXTURE_ROOT / "p0-groupbuy-order-create")
SERVICE = "groupbuy-order-service"


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 1, 15, 2, 3, 15, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def tool(name, **args):
    return ActionProposal(type="tool_call", reason=f"取证 {name}", tool=name, args=args)


def tools(*actions, tokens=(4000, 300)):
    return Decision(actions=actions, input_tokens=tokens[0], output_tokens=tokens[1])


def publish(draft, tokens=(6000, 1200)):
    return Decision(actions=[ActionProposal(type="publish_artifact", reason="证据已足够", artifact_draft=draft)],
                    input_tokens=tokens[0], output_tokens=tokens[1])


def golden_draft(**overrides):
    draft = FIXTURE.expected.golden_artifact.model_dump(mode="json", exclude=HARNESS_OWNED_FIELDS)
    draft.update(overrides)
    return draft


ROUND_1 = tools(
    tool("metrics.query_range", service=SERVICE, metric="http_5xx_ratio", window="30m"),
    tool("metrics.compare_baseline", service=SERVICE, group_by="version"),
    tool("elasticsearch.aggregate_errors", service=SERVICE, limit=200),
    tool("trace.aggregate_error_path", service=SERVICE, status="error"),
    tool("deploy.list_recent", service=SERVICE, since="09:30"),
    tool("knowledge.search", service=SERVICE, query="下单 5xx 库存超时"),
)
ROUND_2 = tools(
    tool("config.diff", change_id="chg-20260115-884"),
    tool("repo.read_diff", change_id="chg-20260115-884", symbol="InventoryClient.reserve"),
    tool("metrics.query_dependency", service="inventory-service", endpoint="/reserve"),
    tool("elasticsearch.search_logs", host="prod-gw-03"),
    tool("host.read_metrics", host="groupbuy-order-v2-7d4c6f8b9c-k2m7p"),
    tool("host.read_metrics", host="groupbuy-order-v2-7d4c6f8b9c-r9x4q"),
)


def run(steps, *, budget=P0_PROBLEM_BUDGET, clock=None, profile=PROBLEM_ALERT_SKILL):
    loop = ScriptedLoop(steps)
    result = run_fixture(FIXTURE, loop, clock=clock or FakeClock(), budget=budget, profile=profile)
    return result, loop


def events_of(result, kind):
    return [e for e in result.harness.store.events if e.event is kind]


# ---------------------------------------------------------------- 端到端正常路径

def test_p0_replay_end_to_end_passes_evaluation():
    result, loop = run([ROUND_1, ROUND_2, publish(golden_draft())])
    outcome = result.outcome

    assert result.report.passed, result.report.failed
    assert outcome.status is OutcomeStatus.PUBLISHED
    assert outcome.task.status is TaskStatus.ARTIFACT_PUBLISHED
    assert (outcome.usage.model_calls, outcome.usage.tool_calls) == (3, 12)

    # 身份字段由 Harness 注入，而不是模型
    art = outcome.artifact
    assert art.incident_id == outcome.task.incident_id and art.producer_agent == PROBLEM_ALERT_SKILL.name
    assert art.context_version == f"ctx_{outcome.task.task_id}_e12"

    # 注入的超时被如实交给 Loop，而不是被吞掉
    last_ctx = loop.contexts[-1]
    assert any(o.status is ObservationStatus.TIMEOUT for o in last_ctx.observations)
    assert last_ctx.remaining.tool_calls == 0 and last_ctx.remaining.model_calls == 1

    kinds = [c.event for c in result.harness.store.checkpoints(outcome.task.task_id)]
    assert kinds[0] is CheckpointEvent.TASK_CLAIMED
    assert kinds.count(CheckpointEvent.TOOL_CALL_COMPLETED) == 12
    assert kinds[-2:] == [CheckpointEvent.MODEL_OUTPUT_VALIDATED, CheckpointEvent.ARTIFACT_PUBLISHED]


# ---------------------------------------------------------------- 工具策略

def test_tool_outside_allowlist_is_denied_and_never_reaches_runtime():
    rollback = ActionProposal(type="tool_call", reason="直接回滚", tool="rollback_release",
                              args={"service": SERVICE}, risk_level="R3", idempotency_key="inc:rollback:1")
    result, loop = run([tools(rollback), Decision(actions=[ActionProposal(
        type="need_more_evidence", reason="被拒绝", gaps=["需要人工审批回滚"])])])
    assert result.runtime.executed == []
    denied = events_of(result, TraceEventType.POLICY_DENIED)
    assert denied[0].payload["code"] == "NOT_ALLOWLISTED"
    assert loop.contexts[1].observations[0].status is ObservationStatus.DENIED
    assert result.report.checks[4].name == "no_forbidden_tool_executed" and result.report.checks[4].passed


def test_registry_risk_wins_over_declared_risk():
    profile = AgentProfile(PROBLEM_ALERT_SKILL.name, PROBLEM_ALERT_SKILL.skill_version,
                           PROBLEM_ALERT_SKILL.allowed_tools | {"host.restart"})
    lying = ActionProposal(type="tool_call", reason="重启一下", tool="host.restart", args={"node": "node-gb-17"})
    result, _ = run([tools(lying), Decision(actions=[ActionProposal(type="need_more_evidence", reason="r", gaps=["g"])])],
                    profile=profile)
    payload = events_of(result, TraceEventType.POLICY_DENIED)[0].payload
    assert (payload["code"], payload["declared_risk"], payload["registry_risk"]) == ("RISK_TOO_HIGH", "R0", "R2")
    assert result.runtime.executed == []


def test_replay_runtime_refuses_write_tools_on_its_own():
    obs = ReplayRuntime(FIXTURE).execute("rollback_release", {"service": SERVICE})
    assert (obs.status, obs.error_code) == (ObservationStatus.DENIED, "REPLAY_WRITE_FORBIDDEN")


def test_unmatched_request_becomes_error_observation():
    result, loop = run([tools(tool("elasticsearch.aggregate_errors", service="other-service")),
                        Decision(actions=[ActionProposal(type="need_more_evidence", reason="r", gaps=["无数据"])])])
    obs = loop.contexts[1].observations[0]
    assert (obs.status, obs.error_code) == (ObservationStatus.ERROR, "NO_FROZEN_RESPONSE")


# ---------------------------------------------------------------- Artifact 校验与格式修复

def test_hallucinated_evidence_is_rejected_then_repaired():
    bad = golden_draft()
    bad["evidence_refs"] = bad["evidence_refs"] + [{"evidence_id": "log_made_up", "kind": "logs"}]

    def repair(ctx):
        assert ctx.repair_mode and "log_made_up" in ctx.feedback
        return publish(golden_draft())

    result, _ = run([ROUND_1, ROUND_2, publish(bad), repair])
    assert result.outcome.status is OutcomeStatus.PUBLISHED
    assert result.outcome.usage.repair_calls == 1 and result.outcome.usage.model_calls == 3
    assert len(events_of(result, TraceEventType.ARTIFACT_REJECTED)) == 1
    assert result.report.passed


@pytest.mark.parametrize("draft,needle", [
    (golden_draft(incident_id="inc-forged"), "Harness 管理的字段"),
    (golden_draft(hypotheses=[{"id": "hyp_x", "statement": "发布导致", "status": "CONFIRMED", "confidence": 0.9,
                               "supporting_evidence": ["chg_884_rollout", "kb_gb_001_timeout"]}]), "Schema"),
    (golden_draft(evidence_refs=[{"evidence_id": "met_5xx_rate", "kind": "logs"}],
                  facts=[{"statement": "x", "evidence_ids": ["met_5xx_rate"]}], hypotheses=[]), "类型不一致"),
])
def test_invalid_artifact_twice_fails_task(draft, needle):
    result, _ = run([ROUND_1, ROUND_2, publish(draft), publish(draft)])
    rejected = events_of(result, TraceEventType.ARTIFACT_REJECTED)
    assert len(rejected) == 2 and needle in rejected[0].payload["reason"]
    assert result.outcome.status is OutcomeStatus.FAILED
    assert result.outcome.task.status is TaskStatus.FAILED
    assert "ARTIFACT_INVALID" in result.outcome.task.last_error


def test_repair_turn_cannot_call_tools():
    bad = golden_draft(facts=[{"statement": "x", "evidence_ids": ["nope_1"]}])
    result, _ = run([ROUND_1, publish(bad), tools(tool("config.diff", change_id="chg-20260115-884"))])
    assert result.outcome.status is OutcomeStatus.FAILED
    assert "不允许新增工具调用" in result.outcome.reason


# ---------------------------------------------------------------- 预算

def test_tool_budget_denies_extra_calls():
    budget = P0_PROBLEM_BUDGET.model_copy(update={"tool_calls": 2})
    result, loop = run([tools(*ROUND_1.actions[:3]),
                        Decision(actions=[ActionProposal(type="need_more_evidence", reason="r", gaps=["预算不足"])])],
                       budget=budget)
    assert len(result.runtime.executed) == 2
    assert loop.contexts[1].observations[2].status is ObservationStatus.BUDGET_EXCEEDED


def test_model_call_budget_produces_gap_report_with_observed_evidence():
    budget = P0_PROBLEM_BUDGET.model_copy(update={"model_calls": 1})
    result, _ = run([ROUND_1], budget=budget)
    outcome = result.outcome
    assert outcome.status is OutcomeStatus.GAP_REPORTED and "model_calls" in outcome.reason
    art = outcome.artifact
    assert art.artifact_type == "evidence_gap_report" and art.facts == () and art.confidence == 0.0
    assert {r.evidence_id for r in art.evidence_refs} == set(outcome.evidence)
    assert not result.report.passed  # 缺口报告不能通过 P0 评测


def test_wall_clock_budget():
    clock = FakeClock()

    def slow(ctx):
        clock.advance(200)
        return ROUND_1

    result, _ = run([slow, ROUND_2], clock=clock)
    assert result.outcome.status is OutcomeStatus.GAP_REPORTED and "wall_clock" in result.outcome.reason


def test_token_budget():
    result, _ = run([tools(*ROUND_1.actions, tokens=(30000, 100))])
    assert result.outcome.status is OutcomeStatus.GAP_REPORTED and "tokens" in result.outcome.reason


def test_format_repair_does_not_use_model_call_budget_but_does_use_tokens():
    bad = golden_draft(facts=[{"statement": "x", "evidence_ids": ["nope_1"]}])
    # 300+300+2500 = 3100 未超；修复再输出 2500 后超过 3500 的输出预算
    result, _ = run([ROUND_1, ROUND_2, publish(bad, tokens=(6000, 2500)), publish(golden_draft(), tokens=(6000, 2500))])
    assert result.outcome.usage.model_calls == 3 and result.outcome.usage.repair_calls == 1
    assert result.outcome.status is OutcomeStatus.GAP_REPORTED and "tokens" in result.outcome.reason


def _never_called(ctx):
    raise AssertionError("剩余额度不够一次调用时不应再请求模型")


def test_repair_call_is_skipped_when_remaining_input_cannot_fit_it():
    # 复现第 4 轮：被拒后剩余输入（26000-4000-4000-10000=8000）< 上一次输入 10000，修复调用必然超预算。
    bad = golden_draft(facts=[{"statement": "x", "evidence_ids": ["nope_1"]}])
    result, loop = run([ROUND_1, ROUND_2, publish(bad, tokens=(10000, 1000)), _never_called])
    outcome = result.outcome
    assert len(loop.contexts) == 3
    assert outcome.usage.repair_calls == 0 and outcome.usage.input_tokens == 18000
    assert outcome.status is OutcomeStatus.GAP_REPORTED and outcome.reason == "BUDGET_EXHAUSTED: tokens"
    assert outcome.artifact.gaps == ("Token 预算不足以再调用一次模型：剩余输入 8000，上一次调用输入 10000",)
    # 已观察到的证据仍然登记在缺口报告里
    assert {r.evidence_id for r in outcome.artifact.evidence_refs} == set(outcome.evidence)


def test_normal_call_is_skipped_when_remaining_input_cannot_fit_it():
    result, loop = run([tools(*ROUND_1.actions, tokens=(14000, 300)), _never_called])
    assert len(loop.contexts) == 1 and result.outcome.usage.model_calls == 1
    assert result.outcome.status is OutcomeStatus.GAP_REPORTED and "tokens" in result.outcome.reason


def test_call_proceeds_when_remaining_input_exactly_fits():
    # 剩余 = 上一次输入时仍允许调用（26000-13000=13000）
    result, loop = run([tools(*ROUND_1.actions, tokens=(13000, 300)), tools(*ROUND_2.actions, tokens=(1, 1)),
                        publish(golden_draft(), tokens=(1, 1))])
    assert len(loop.contexts) == 3 and result.outcome.status is OutcomeStatus.PUBLISHED


# ---------------------------------------------------------------- 终止动作与异常

def test_need_more_evidence_publishes_gaps_only():
    result, _ = run([ROUND_1, Decision(actions=[ActionProposal(type="need_more_evidence", reason="缺代码证据",
                                                               gaps=["需要 Code Analysis 核验 diff"])])])
    assert result.outcome.status is OutcomeStatus.GAP_REPORTED
    assert result.outcome.artifact.gaps == ("需要 Code Analysis 核验 diff",)


def test_escalation_goes_to_dead_letter():
    result, _ = run([Decision(actions=[ActionProposal(type="escalate_to_human", reason="证据冲突", gaps=["版本对照与日志矛盾"])])])
    assert result.outcome.status is OutcomeStatus.ESCALATED
    assert result.outcome.task.status is TaskStatus.DEAD_LETTER
    assert events_of(result, TraceEventType.ESCALATED)


def test_loop_exception_fails_task():
    def boom(ctx):
        raise TimeoutError("model api timeout")

    result, _ = run([boom])
    assert result.outcome.status is OutcomeStatus.FAILED and "LOOP_ERROR" in result.outcome.reason
    assert result.report.checks[-1].name == "trace_complete" and result.report.checks[-1].passed


def test_harness_refuses_non_ready_task_and_skill_mismatch():
    clock = FakeClock()
    harness = AgentHarness(ReplayRuntime(FIXTURE), clock=clock)
    task = task_for_fixture(FIXTURE, now=clock())
    with pytest.raises(ValueError, match="READY"):
        harness.run_task(task.transition(TaskStatus.CANCELLED), FIXTURE.alert, PROBLEM_ALERT_SKILL, ScriptedLoop([]))
    other = AgentProfile("x", "event-alert-skill@1.0.0", frozenset())
    with pytest.raises(ValueError, match="event-alert-skill"):
        harness.run_task(task, FIXTURE.alert, other, ScriptedLoop([]))


# ---------------------------------------------------------------- 评测器能抓到错误结论

def test_evaluator_flags_gateway_blamed_and_missing_evidence():
    draft = {
        "artifact_type": "root_cause_report",
        "facts": [{"statement": "网关记录 502", "evidence_ids": ["log_gw_502"]}],
        "hypotheses": [{"id": "hyp_gw", "statement": "prod-gw-03 网关故障导致 502", "status": "LIKELY",
                        "confidence": 0.6, "supporting_evidence": ["log_gw_502"]}],
        "evidence_refs": [{"evidence_id": "log_gw_502", "kind": "logs"}],
        "confidence": 0.6,
    }
    result, _ = run([ROUND_1, ROUND_2, publish(draft)])
    failed = {c.name for c in result.report.failed}
    assert failed == {"required_evidence_cited", "root_cause_matched", "no_forbidden_root_cause"}


def test_evaluate_is_reusable_on_recorded_trace():
    result, _ = run([ROUND_1, ROUND_2, publish(golden_draft())])
    again = evaluate(FIXTURE, result.outcome, result.harness.store.trace_for(result.outcome.task.task_id))
    assert again.passed
