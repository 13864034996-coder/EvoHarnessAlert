"""DeepSeek 接入的离线测试：不访问网络，用 MockTransport 和假模型代替 DeepSeek。"""
import json

import httpx
import pytest
from pydantic import SecretStr

from app.contracts import Severity
from app.contracts.task import TaskKind
from app.core.config import Settings
from app.orchestration import (
    SLOT_PRIORITIES,
    IncidentOrchestrator,
    MemoryRunStore,
    MemoryTaskQueue,
    ReplayRuntime,
    Worker,
    drive,
    evaluate_incident,
)
from app.orchestration.llm import (
    DeepSeekClient,
    LLMAgentLoop,
    ModelCallError,
    ModelConfigError,
    ModelOutputError,
    ModelReply,
    UsageMeter,
    deepseek_loop_factory,
    render_context,
)
from app.orchestration.loop import LoopContext, RemainingBudget
from app.orchestration.llm import ERROR_MARK, balance_closing_brackets, error_excerpt, parse_decision, repair_message
from app.orchestration.prompts import ACTION_CONTRACT, ARTIFACT_CONTRACT, system_prompt
from app.orchestration.tools import COORDINATOR, PROBLEM_ALERT_SKILL, SAFETY_AGENT
from test_orchestration import FIXTURE, FakeClock, golden_draft
from test_workflow import BASE_SCRIPTS, PLAN_ALL

FAKE_KEY = "sk-test-0000000000000000000000000000"


def settings(**overrides):
    return Settings(_env_file=None, deepseek_api_key=SecretStr(FAKE_KEY), **overrides)


def ok_body(content, prompt=1200, completion=300, hit=800, finish="stop"):
    return {"model": "deepseek-chat", "choices": [{"message": {"role": "assistant", "content": content},
                                                     "finish_reason": finish}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "prompt_cache_hit_tokens": hit}}


# ---------------------------------------------------------------- 客户端

def test_client_request_shape_and_usage():
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=ok_body('{"actions": []}'))

    meter = UsageMeter()
    client = DeepSeekClient(settings(), meter=meter, transport=httpx.MockTransport(handler))
    reply = client.complete_json([{"role": "user", "content": "json"}], model="deepseek-chat",
                                 max_tokens=500, temperature=0.1, agent="problem-alert-agent")
    assert seen["path"] == "/chat/completions" and seen["auth"] == f"Bearer {FAKE_KEY}"
    assert seen["body"]["response_format"] == {"type": "json_object"} and seen["body"]["max_tokens"] == 500
    assert (reply.input_tokens, reply.output_tokens, reply.cache_hit_tokens) == (1200, 300, 800)
    assert meter.calls == 1 and meter.by_agent["problem-alert-agent"]["output_tokens"] == 300
    # 800 命中 * 0.2 + 400 未命中 * 2 + 300 输出 * 3，单位：元 / 百万 Token
    assert meter.estimated_cost_cny == pytest.approx((800 * 0.2 + 400 * 2 + 300 * 3) / 1e6)


def test_client_errors_never_echo_secrets_or_body():
    def handler(request):
        return httpx.Response(401, json={"error": {"type": "authentication_error", "code": "invalid_api_key",
                                                   "message": f"key {FAKE_KEY} is invalid; order_id=12345"}})

    client = DeepSeekClient(settings(), transport=httpx.MockTransport(handler))
    with pytest.raises(ModelCallError) as exc:
        client.complete_json([], model="m", max_tokens=10, temperature=0, agent="a")
    message = str(exc.value)
    assert "401" in message and "authentication_error" in message
    assert FAKE_KEY not in message and "order_id" not in message
    assert exc.value.__cause__ is None


def test_client_network_error_and_missing_key():
    def handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    client = DeepSeekClient(settings(), transport=httpx.MockTransport(handler))
    with pytest.raises(ModelCallError, match="ConnectTimeout"):
        client.complete_json([], model="m", max_tokens=10, temperature=0, agent="a")
    with pytest.raises(ModelConfigError, match="DEEPSEEK_API_KEY"):
        DeepSeekClient(Settings(_env_file=None))


def test_settings_repr_hides_key():
    assert FAKE_KEY not in repr(settings()) and FAKE_KEY not in str(settings().model_dump())


# ---------------------------------------------------------------- Loop：解析与格式修复

class FakeChatModel:
    """按 Agent 名称依次返回预设 JSON；记录收到的消息。"""

    def __init__(self, responses: dict[str, list]):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.messages: list[tuple[str, list[dict]]] = []

    def complete_json(self, messages, *, model, max_tokens, temperature, agent):
        self.messages.append((agent, messages))
        item = self.responses[agent].pop(0)
        content, finish = item if isinstance(item, tuple) else (item, "stop")
        return ModelReply(content=content, input_tokens=2000, output_tokens=400, cache_hit_tokens=0,
                          model=model, finish_reason=finish)


def ctx_for(profile=PROBLEM_ALERT_SKILL, kind=TaskKind.SKILL, **kw):
    from app.orchestration import task_for_fixture
    task = task_for_fixture(FIXTURE, now=FakeClock()()).model_copy(update={"kind": kind, "skill_version": profile.skill_version,
                                                                           "capability": None})
    defaults = dict(task=task, alert=FIXTURE.alert, step=1, observations=(), evidence=(),
                    remaining=RemainingBudget(3, 12, 26000, 3500))
    defaults.update(kw)
    return LoopContext(**defaults)


TOOL_JSON = json.dumps({"actions": [{"type": "tool_call", "reason": "看错误率", "tool": "metrics.query_range",
                                     "args": {"service": "groupbuy-order-service", "metric": "http_5xx_ratio"}}]})


def test_valid_json_becomes_decision_with_token_usage():
    model = FakeChatModel({"problem-alert-agent": [TOOL_JSON]})
    decision = LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat").decide(ctx_for())
    assert decision.actions[0].tool == "metrics.query_range"
    assert (decision.input_tokens, decision.output_tokens) == (2000, 400)


@pytest.mark.parametrize("bad", [
    "这不是 JSON",
    '{"actions": []}',
    '{"actions": [{"type": "tool_call", "reason": "x"}]}',        # 缺 tool
    ('{"actions": [{"type": "tool_call", "reason": "x", "tool": "metrics.query', "length"),  # 被截断
])
def test_invalid_output_gets_exactly_one_repair(bad):
    model = FakeChatModel({"problem-alert-agent": [bad, TOOL_JSON]})
    decision = LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat").decide(ctx_for())
    assert decision.actions[0].tool == "metrics.query_range"
    assert (decision.input_tokens, decision.output_tokens) == (4000, 800)  # 两次调用的 Token 都计入
    repair_prompt = model.messages[1][1][-1]["content"]
    assert "无法通过格式校验" in repair_prompt
    # 逐次留痕：第一次带错误原因和原文片段，修复那次标记为 format_repair
    first, retry = decision.calls
    assert first.format_error and not first.format_repair
    assert first.content_excerpt.replace(ERROR_MARK, "") == (bad if isinstance(bad, str) else bad[0])
    assert retry.format_repair and retry.format_error is None and retry.content_excerpt is None
    assert [c.input_tokens for c in decision.calls] == [2000, 2000]


def test_valid_first_call_records_single_call_without_excerpt():
    model = FakeChatModel({"problem-alert-agent": [TOOL_JSON]})
    decision = LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat").decide(ctx_for())
    (call,) = decision.calls
    assert call.format_error is None and call.content_excerpt is None and call.finish_reason == "stop"


def test_terminal_action_mixed_with_another_is_a_format_error():
    # 推测的第 2–4 轮汇总失败形态：把报告拆成第二个发布动作，违反“终止动作必须单独出现”。
    two = json.dumps({"actions": [
        {"type": "publish_decision", "reason": "r", "decision_draft": {"kind": "CONCLUDE", "rationale": "r"}},
        {"type": "publish_artifact", "reason": "r", "artifact_draft": {"artifact_type": "root_cause_report"}}]})
    model = FakeChatModel({"problem-alert-agent": [two, TOOL_JSON]})
    decision = LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat").decide(ctx_for())
    assert "终止类动作必须单独出现" in decision.calls[0].format_error


def test_invalid_twice_raises():
    model = FakeChatModel({"problem-alert-agent": ["nope", "still nope"]})
    with pytest.raises(ModelOutputError) as info:
        LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat").decide(ctx_for())
    assert [c.content_excerpt for c in info.value.calls] == [ERROR_MARK + "nope", ERROR_MARK + "still nope"]
    assert [c.format_repair for c in info.value.calls] == [False, True]


def test_harness_traces_every_http_call_and_bills_failed_repairs():
    from app.orchestration import run_fixture
    from app.orchestration.evaluation import P0_PROBLEM_BUDGET
    from app.orchestration.store import TraceEventType

    model = FakeChatModel({"problem-alert-agent": ["坏输出 1", TOOL_JSON, "坏输出 2", "坏输出 3"]})
    loop = LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat")
    result = run_fixture(FIXTURE, loop, clock=FakeClock(), budget=P0_PROBLEM_BUDGET, profile=PROBLEM_ALERT_SKILL)
    decisions = [e.payload for e in result.harness.store.events if e.event is TraceEventType.MODEL_DECISION]

    ok, failed = decisions
    assert (ok["http_calls"], ok["format_repairs"], ok["input_tokens"]) == (2, 1, 4000)
    assert ok["calls"][0]["content_excerpt"] == ERROR_MARK + "坏输出 1" and "content_excerpt" not in ok["calls"][1]
    # 修复后仍失败：任务失败，但两次调用照样计费、留痕
    assert failed["actions"] == [] and failed["http_calls"] == 2
    assert [c["content_excerpt"] for c in failed["calls"]] == [ERROR_MARK + "坏输出 2", ERROR_MARK + "坏输出 3"]
    assert "LOOP_ERROR" in result.outcome.reason
    assert result.outcome.usage.input_tokens == 8000 and result.outcome.usage.model_calls == 2
    # 失败时也落 Checkpoint：重试从这里恢复用量，失败那两次调用不会被“免单”
    last = result.harness.store.checkpoints(result.outcome.task.task_id)[-1]
    assert last.event.value == "task_failed" and last.usage["input_tokens"] == 8000


def test_error_excerpt_keeps_the_text_around_a_late_json_error():
    # 第 6 轮 run-08：语法错误在约 3000 字符处，旧逻辑只存前 2000 字符，看不到出错的地方。
    content = '{"actions": [' + "x" * 3000 + 'BROKEN"here' + "y" * 1000
    pos = content.index("BROKEN")
    excerpt = error_excerpt(content, pos)
    assert len(excerpt) <= 2100 and excerpt.startswith('{"actions": [')
    assert ERROR_MARK + 'BROKEN"here' in excerpt and "省略" in excerpt


def test_repair_message_quotes_the_text_at_the_error_position():
    content = '{"actions": [{"type": "need_more_evidence", "reason": "引用了"原文"", "gaps": ["g"]}]}'
    with pytest.raises(ValueError) as info:
        parse_decision(content)
    message = repair_message(info.value, content)
    assert ERROR_MARK in message and "引用了" in message and "「」" in message


def test_max_tokens_follow_remaining_budget():
    seen = {}

    class Spy(FakeChatModel):
        def complete_json(self, messages, *, model, max_tokens, temperature, agent):
            seen["max_tokens"] = max_tokens
            return super().complete_json(messages, model=model, max_tokens=max_tokens, temperature=temperature, agent=agent)

    LLMAgentLoop(Spy({"problem-alert-agent": [TOOL_JSON]}), PROBLEM_ALERT_SKILL, model="m").decide(
        ctx_for(remaining=RemainingBudget(1, 1, 5000, 900)))
    assert seen["max_tokens"] == 900


# ---------------------------------------------------------------- 提示词与上下文

def test_render_context_lists_only_allowed_tools_and_no_secrets():
    text = render_context(ctx_for(), PROBLEM_ALERT_SKILL)
    assert "metrics.query_range" in text and "rollback_release" not in text
    assert FAKE_KEY not in text and "请输出 JSON" in text


def test_coordinator_context_carries_required_skills_and_no_tools():
    text = render_context(ctx_for(COORDINATOR, TaskKind.PLANNING), COORDINATOR)
    assert "必选 Skill" in text and "'problem'" in text and "你不能调用任何工具" in text


def test_repair_feedback_is_rendered():
    text = render_context(ctx_for(repair_mode=True, feedback="引用了未观察到的证据: x"), PROBLEM_ALERT_SKILL)
    assert "上一次提交被拒绝" in text and "不能再调用工具" in text


def test_system_prompts_match_roles():
    planning = system_prompt(COORDINATOR, TaskKind.PLANNING)
    synthesis = system_prompt(COORDINATOR, TaskKind.SYNTHESIS)
    skill = system_prompt(PROBLEM_ALERT_SKILL, TaskKind.SKILL)
    safety = system_prompt(SAFETY_AGENT, TaskKind.SAFETY_REVIEW)
    assert '"kind": "PLAN"' in planning and ARTIFACT_CONTRACT not in planning
    assert "CONCLUDE" in synthesis and ARTIFACT_CONTRACT in synthesis
    assert "Problem Alert Skill" in skill and ARTIFACT_CONTRACT in skill
    assert "R3 只能 NEEDS_HUMAN" in safety and "not_event_host_misjudged" in safety
    assert all("JSON" in p for p in (planning, synthesis, skill, safety))


def test_action_contract_forbids_publishing_before_seeing_tool_results():
    # 第 6 轮：10 次运行里 14 次把 tool_call 和 publish 放进同一次输出（预写结论）。
    assert "不能在看到工具结果之前预先写好结论" in ACTION_CONTRACT and "「」" in ACTION_CONTRACT


def test_problem_skill_must_check_dependency_health_on_downstream_timeout():
    # 第 5 轮 run-03：Problem Skill 没查依赖自身健康，报告缺 dep_inventory_health。
    prompt = system_prompt(PROBLEM_ALERT_SKILL, TaskKind.SKILL)
    assert "metrics.query_dependency" in prompt and "metrics.query_dependency" in PROBLEM_ALERT_SKILL.allowed_tools
    assert "inventory" not in prompt  # 通用排查规则，不针对具体样例


def test_synthesis_prompt_shows_conclude_with_report_in_one_action():
    # 第 4 轮真实回放：模型两次都只给 decision_draft、漏掉报告。提示词必须示范完整动作。
    synthesis = system_prompt(COORDINATOR, TaskKind.SYNTHESIS)
    conclude = synthesis[synthesis.index("1. 结论充分"):synthesis.index("2. 存在关键缺口")]
    assert '"type": "publish_decision"' in conclude
    assert conclude.index('"decision_draft"') < conclude.index('"artifact_draft"')
    assert '"artifact_type": "root_cause_report"' in conclude and "缺一不可" in conclude


# ---------------------------------------------------------------- 端到端：模型 JSON -> Decision -> 编排

def as_json(decision):
    return json.dumps({"actions": [a.model_dump(mode="json") for a in decision.actions]}, ensure_ascii=False)


def test_full_incident_through_llm_loop_with_fake_model():
    from test_workflow import publish_decision

    incident_id = f"inc-{FIXTURE.alert.alert_id}"
    accepted = [f"art-{incident_id}:r1:{s}" for s in ("business", "event", "host", "problem")]
    conclude = publish_decision({"kind": "CONCLUDE", "rationale": "多类证据一致", "accepted_artifact_ids": accepted},
                                report=golden_draft())
    responses = {
        "coordinator": [as_json(BASE_SCRIPTS["plan"][0]), as_json(conclude)],
        "problem-alert-agent": [as_json(d) for d in BASE_SCRIPTS["r1:problem"]],
        "event-alert-agent": [as_json(d) for d in BASE_SCRIPTS["r1:event"]],
        "business-alert-agent": [as_json(d) for d in BASE_SCRIPTS["r1:business"]],
        "host-alert-agent": [as_json(d) for d in BASE_SCRIPTS["r1:host"]],
    }
    fake = FakeChatModel(responses)
    clock = FakeClock()
    store, queue = MemoryRunStore(), MemoryTaskQueue(clock)
    orch = IncidentOrchestrator(store, queue, clock=clock)
    factory = deepseek_loop_factory(fake, settings())
    workers = [Worker(f"w{i}", queue=queue, store=store, runtime=ReplayRuntime(FIXTURE),
                      resolver=orch.resolver(factory), priorities=SLOT_PRIORITIES[Severity.P3], clock=clock)
               for i in range(2)]
    assert orch.open_incident(FIXTURE.alert) == incident_id
    drive(orch, workers, incident_id)

    report = evaluate_incident(FIXTURE, store, incident_id)
    assert report.passed, report.failed
    assert all(not v for v in fake.responses.values())  # 每个预设回复都被消费
    plan_messages = next(m for agent, m in fake.messages if agent == "coordinator")
    assert "必选 Skill" in plan_messages[1]["content"]
    assert PLAN_ALL["tasks"][0]["skill"] == "problem"


# ---------------------------------------------------------------- 拒绝信息要能指导修复

def test_rejection_message_names_the_field_and_value():
    from pydantic import ValidationError

    from app.contracts import ArtifactV1
    from app.orchestration.harness import format_validation_errors

    with pytest.raises(ValidationError) as exc:
        ArtifactV1.model_validate({
            "artifact_id": "a", "version": 1, "incident_id": "i", "task_id": "t", "artifact_type": "x",
            "producer_agent": "p", "producer_skill_version": "problem-alert-skill@1.0.0", "context_version": "c",
            "confidence": 0.5, "gaps": ["g"],
            "hypotheses": [{"id": "hyp_a", "statement": "s", "confidence": 0.5, "counter_evidence": "dep_inventory_health"}],
            "next_task_proposals": [{"capability": "business", "goal": "g"}],
        })
    message = format_validation_errors(exc.value)
    assert "hypotheses.0.counter_evidence" in message and '"dep_inventory_health"' in message
    assert "next_task_proposals.0.capability" in message and '"business"' in message


def test_rejected_draft_is_kept_in_trace():
    from test_orchestration import ROUND_1, publish, run

    bad = golden_draft(artifact_type=123)  # 第一个字段，确保落在 2000 字符的摘录范围内
    result, _ = run([ROUND_1, publish(bad), publish(golden_draft())])
    rejected = [e for e in result.harness.store.events if e.event.value == "ARTIFACT_REJECTED"][0]
    assert "artifact_type" in rejected.payload["reason"] and "123" in rejected.payload["reason"]
    assert rejected.payload["draft_excerpt"].startswith('{"artifact_type": 123')
    assert len(rejected.payload["draft_excerpt"]) <= 2000


def test_single_string_is_wrapped_into_list_and_recorded():
    from test_orchestration import ROUND_1, ROUND_2, publish, run

    draft = golden_draft()
    draft["hypotheses"][1]["counter_evidence"] = "dep_inventory_health"
    draft["gaps"] = "node-gb-21 未核验"
    result, _ = run([ROUND_1, ROUND_2, publish(draft)])
    assert result.outcome.status.value == "PUBLISHED"
    assert result.outcome.artifact.hypotheses[1].counter_evidence == ("dep_inventory_health",)
    published = [e for e in result.harness.store.events if e.event.value == "ARTIFACT_PUBLISHED"][0]
    assert published.payload["normalized_fields"] == ["gaps", "hypotheses.1.counter_evidence"]


def test_handoff_summary_keeps_every_id_within_budget():
    from app.contracts import ArtifactV1
    from app.orchestration.llm import HANDOFF_SUMMARY_MAX_CHARS, artifact_summary

    golden = FIXTURE.expected.golden_artifact
    verbose = golden.model_copy(update={"facts": tuple(f.model_copy(update={"statement": f.statement * 6})
                                                        for f in golden.facts)})
    ArtifactV1.model_validate(verbose.model_dump())  # 仍是合法 Artifact
    text = artifact_summary(verbose)
    assert len(text) <= HANDOFF_SUMMARY_MAX_CHARS
    for ref in verbose.evidence_refs:
        assert ref.evidence_id in text
    for h in verbose.hypotheses:
        assert h.id in text and h.status.value in text
    full = artifact_summary(golden)
    assert all(f.statement in full for f in golden.facts)  # 篇幅允许时保留完整陈述


# ---------------------------------------------------------------- 尾部括号修正（第 7 轮 run-04）

NEED_MORE = {"type": "need_more_evidence", "reason": "缺代码证据", "gaps": ["需要核验 diff"]}


@pytest.mark.parametrize("broken,fixed", [
    # 多一个 }：run-04 的形态（关闭 action 后又写了一个 }，再写 ]）
    ('{"actions":[{"a":{"b":[1]}}}]}', '{"actions":[{"a":{"b":[1]}}]}'),
    # 结尾少写 ]
    ('{"actions":[{"a":1}}', '{"actions":[{"a":1}]}'),
    # 字符串里的括号和转义引号不参与计数
    ('{"actions":[{"s":"x}]\\"}"}}}]}', '{"actions":[{"s":"x}]\\"}"}]}'),
])
def test_balance_closing_brackets_rewrites_only_the_tail(broken, fixed):
    assert balance_closing_brackets(broken) == fixed
    json.loads(fixed)


@pytest.mark.parametrize("not_fixable", [
    '{"actions":[{"a":1}] "extra": 2}',          # 错配后面还有正文
    '{"actions":[{"a":1},]}',                    # 不是括号问题
    '{"actions":[{"a":1}]}',                     # 本来就合法
])
def test_balance_closing_brackets_leaves_other_errors_to_the_model(not_fixable):
    assert balance_closing_brackets(not_fixable) is None


def test_trailing_brace_error_is_fixed_without_a_second_model_call():
    broken = json.dumps({"actions": [NEED_MORE]}, ensure_ascii=False)[:-2] + "}}]}"
    model = FakeChatModel({"problem-alert-agent": [broken]})   # 只给一次回复：再调用会 IndexError
    decision = LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat").decide(ctx_for())
    (call,) = decision.calls
    assert call.auto_fixed and call.format_error and ERROR_MARK in call.content_excerpt
    assert list(decision.actions[0].gaps) == ["需要核验 diff"] and decision.input_tokens == 2000


def test_auto_fixed_output_still_goes_through_action_validation():
    # 括号修好了，但动作本身不合法（缺 tool）：仍按格式错误交给模型修复
    broken = '{"actions":[{"type":"tool_call","reason":"x"}}]}'
    model = FakeChatModel({"problem-alert-agent": [broken, TOOL_JSON]})
    decision = LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat").decide(ctx_for())
    assert not decision.calls[0].auto_fixed and decision.calls[1].format_repair


# ---------------------------------------------------------------- 第 9 轮基线暴露的提示词问题

def test_artifact_contract_defines_hypothesis_conventions():
    # P1 / P2 磁盘：把“X 不是原因”写成 LIKELY 假设；优惠券：两个无法区分的原因之一被升为 LIKELY
    assert "标 RULED_OUT" in ARTIFACT_CONTRACT and "不要写成“X 不是原因”" in ARTIFACT_CONTRACT
    assert "都只能标 HYPOTHESIS" in ARTIFACT_CONTRACT and "知识库" in ARTIFACT_CONTRACT


def test_host_skill_must_compare_pods_across_nodes():
    from app.orchestration.tools import HOST_ALERT_SKILL
    prompt = system_prompt(HOST_ALERT_SKILL, TaskKind.SKILL)
    assert "group_by=pod" in prompt and "metrics.compare_baseline" in HOST_ALERT_SKILL.allowed_tools


def test_coordinator_prompts_limit_evidence_tasks_to_available_experts():
    # 优惠券样例：Coordinator 7 次申请不存在的 logs / metrics / change 专家能力
    for kind in (TaskKind.PLANNING, TaskKind.SYNTHESIS):
        assert "kind=evidence" in system_prompt(COORDINATOR, kind) and "kind=skill" in system_prompt(COORDINATOR, kind)


def test_balance_closing_brackets_appends_missing_outer_brace():
    # 第 10 轮公开样例：结尾少一个最外层 }
    assert balance_closing_brackets('{"actions":[{"a":{"b":[1]}}]') == '{"actions":[{"a":{"b":[1]}}]}'
    assert balance_closing_brackets('{"actions":[{"s":"unterminated') is None   # 字符串没闭合不是括号问题


def test_repair_reply_also_gets_the_bracket_fix():
    broken_first = '{"actions": [' + json.dumps(NEED_MORE, ensure_ascii=False) + ']] x'      # 不可自动修正
    broken_repair = json.dumps({"actions": [NEED_MORE]}, ensure_ascii=False)[:-2] + "}}]}"  # 多一个 }
    model = FakeChatModel({"problem-alert-agent": [broken_first, broken_repair]})
    decision = LLMAgentLoop(model, PROBLEM_ALERT_SKILL, model="deepseek-chat").decide(ctx_for())
    first, retry = decision.calls
    assert not first.auto_fixed and retry.format_repair and retry.auto_fixed
    assert list(decision.actions[0].gaps) == ["需要核验 diff"]


def test_synthesis_prompt_requires_complete_root_cause_citations():
    synthesis = system_prompt(COORDINATOR, TaskKind.SYNTHESIS)
    assert "每一类独立证据" in synthesis and "counter_evidence" in synthesis


def test_hypothesis_contract_separates_localization_from_mechanism():
    # 留出集 C / 开发集 RE2-OB：定位到唯一容器却只标 HYPOTHESIS
    assert "区分“定位”和“机理”" in ARTIFACT_CONTRACT


def test_event_skill_checks_ratio_and_volume_for_count_based_alerts():
    from app.orchestration.tools import EVENT_ALERT_SKILL
    prompt = system_prompt(EVENT_ALERT_SKILL, TaskKind.SKILL)
    assert "request_rate" in prompt and "作用范围" in prompt


def test_event_skill_can_query_the_metrics_its_prompt_asks_for():
    # devfix1：提示词要求查 request_rate，但 Event 白名单里没有 metrics.query_range
    from app.orchestration.tools import EVENT_ALERT_SKILL
    assert "metrics.query_range" in EVENT_ALERT_SKILL.allowed_tools
