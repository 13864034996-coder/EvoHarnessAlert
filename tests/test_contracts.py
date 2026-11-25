"""合同层测试：Action / Observation / ArtifactV1 / Task 状态机 / 冻结回放样例。"""
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.contracts import (
    ActionProposal,
    ArtifactV1,
    Capability,
    InvalidTransition,
    Observation,
    ObservationStatus,
    Stage,
    Task,
    TaskBudget,
    TaskKind,
    TaskStatus,
    iter_fixtures,
    load_fixture,
)
from app.contracts.replay import FIXTURE_ROOT, AmbiguousFrozenResponse, ReplayFixture, failed_observations

P0_FIXTURE = FIXTURE_ROOT / "p0-groupbuy-order-create"
NOW = datetime(2026, 1, 15, 10, 4, tzinfo=timezone(timedelta(hours=8)))


# ---------------------------------------------------------------- ArtifactV1

def _artifact(**overrides):
    base = {
        "artifact_id": "art-1", "version": 1, "incident_id": "inc-1", "task_id": "task-1",
        "artifact_type": "log_evidence_pack", "producer_agent": "log", "producer_skill_version": "problem-alert-skill@1.0.0",
        "context_version": "ctx_v1", "confidence": 0.7,
        "evidence_refs": [
            {"evidence_id": "log_a", "kind": "logs"}, {"evidence_id": "trace_a", "kind": "traces"},
            {"evidence_id": "chg_a", "kind": "change"}, {"evidence_id": "kb_a", "kind": "knowledge"},
        ],
        "facts": [{"statement": "错误集中在库存超时", "evidence_ids": ["log_a"]}],
    }
    base.update(overrides)
    return ArtifactV1.model_validate(base)


def test_fact_without_evidence_is_rejected():
    with pytest.raises(ValidationError):
        _artifact(facts=[{"statement": "没有证据的事实", "evidence_ids": []}])


def test_fact_citing_unregistered_evidence_is_rejected():
    with pytest.raises(ValidationError, match="未登记"):
        _artifact(facts=[{"statement": "x", "evidence_ids": ["log_missing"]}])


@pytest.mark.parametrize("support,ok", [
    (["log_a", "trace_a"], True),
    (["log_a"], False),                # 只有一类
    (["chg_a", "kb_a"], False),        # 知识库不计入独立证据
    (["log_a", "kb_a"], False),
    (["chg_a", "log_a", "kb_a"], True),
])
def test_confirmed_needs_two_independent_realtime_kinds(support, ok):
    hyp = {"id": "hyp_1", "statement": "发布导致超时", "status": "CONFIRMED", "confidence": 0.8, "supporting_evidence": support}
    if ok:
        assert _artifact(hypotheses=[hyp]).hypotheses[0].status.value == "CONFIRMED"
    else:
        with pytest.raises(ValidationError, match="CONFIRMED"):
            _artifact(hypotheses=[hyp])


def test_hypothesis_status_below_confirmed_allows_single_evidence():
    hyp = {"id": "hyp_1", "statement": "可能是发布", "status": "LIKELY", "confidence": 0.5, "supporting_evidence": ["chg_a"]}
    assert _artifact(hypotheses=[hyp]).hypotheses[0].confidence == 0.5


def test_at_most_three_hypotheses():
    hyps = [{"id": f"hyp_{i}", "statement": "s", "confidence": 0.1} for i in range(4)]
    with pytest.raises(ValidationError):
        _artifact(hypotheses=hyps)


def test_empty_artifact_must_explain_gaps():
    with pytest.raises(ValidationError, match="gaps"):
        _artifact(facts=[])
    assert _artifact(facts=[], gaps=["日志查询超时"]).gaps == ("日志查询超时",)


def test_artifact_is_immutable_and_rejects_unknown_fields():
    art = _artifact()
    with pytest.raises(ValidationError):
        art.confidence = 0.1
    with pytest.raises(ValidationError):
        _artifact(root_cause="模型多输出的字段")


def test_publish_key_is_stable():
    assert _artifact().publish_key == "inc-1:task-1:log_evidence_pack:v1"


# ---------------------------------------------------------------- ActionProposal

def test_tool_call_requires_tool():
    with pytest.raises(ValidationError):
        ActionProposal(type="tool_call", reason="查日志")
    action = ActionProposal(type="tool_call", reason="查日志", tool="elasticsearch.search_logs", args={"service": "a"})
    assert action.risk_level.value == "R0"


@pytest.mark.parametrize("kwargs", [
    {"type": "tool_call", "reason": "r", "tool": "Bad Name"},
    {"type": "need_more_evidence", "reason": "r"},                         # 缺 gaps
    {"type": "publish_artifact", "reason": "r"},                           # 缺草稿
    {"type": "escalate_to_human", "reason": "r", "gaps": ["g"], "tool": "a.b"},
    {"type": "tool_call", "reason": "r", "tool": "deploy.rollback", "risk_level": "R3"},  # 写动作缺幂等键
    {"type": "tool_call", "reason": "r", "tool": "db.drop", "risk_level": "R4", "idempotency_key": "k" * 8},
])
def test_invalid_action_proposals(kwargs):
    with pytest.raises(ValidationError):
        ActionProposal(**kwargs)


def test_write_action_with_idempotency_key_passes_contract():
    action = ActionProposal(type="tool_call", reason="r", tool="ticket.create", risk_level="R1", idempotency_key="inc-1:ticket:1")
    assert action.idempotency_key


# ---------------------------------------------------------------- Observation

def test_failed_observation_needs_error_code_and_no_evidence():
    meta = {"duration_ms": 8000}
    with pytest.raises(ValidationError):
        Observation(tool="a.b", status="timeout", summary="超时", runtime_meta=meta)
    with pytest.raises(ValidationError):
        Observation(tool="a.b", status="timeout", summary="超时", error_code="T", runtime_meta=meta,
                    evidence=[{"evidence_id": "log_x", "kind": "logs", "summary": "s", "source_ref": "log://x"}])
    obs = Observation(tool="a.b", status="timeout", summary="超时", error_code="TOOL_TIMEOUT", runtime_meta=meta)
    assert obs.status is ObservationStatus.TIMEOUT


# ---------------------------------------------------------------- Task 状态机

def _task(**overrides):
    base = dict(
        task_id="task-1", incident_id="inc-1", kind=TaskKind.EVIDENCE, stage=Stage.DYNAMIC_EVIDENCE_COLLECTION,
        capability=Capability.LOGS, goal="聚类错误日志", priority="P0", skill_version="problem-alert-skill@1.0.0",
        budget=TaskBudget(model_calls=3, tool_calls=12, input_tokens=26000, output_tokens=3500, wall_clock_seconds=180),
        deadline_at=NOW + timedelta(seconds=90), idempotency_key="inc-1:task-1",
    )
    base.update(overrides)
    return Task(**base)


def test_happy_path_and_lease_bookkeeping():
    lease = NOW + timedelta(seconds=90)
    task = _task().transition(TaskStatus.CLAIMED, worker_id="w1", lease_until=lease)
    assert (task.attempt, task.claimed_by) == (1, "w1")
    task = task.transition(TaskStatus.RUNNING, worker_id="w1")
    task = task.transition(TaskStatus.ARTIFACT_PUBLISHED)
    assert task.claimed_by is None and task.lease_until is None
    task = task.transition(TaskStatus.COMPLETED)
    assert task.is_terminal


def test_only_lease_holder_can_start_running():
    task = _task().transition(TaskStatus.CLAIMED, worker_id="w1", lease_until=NOW)
    with pytest.raises(InvalidTransition, match="租约"):
        task.transition(TaskStatus.RUNNING, worker_id="w2")


@pytest.mark.parametrize("src,dst", [
    (TaskStatus.READY, TaskStatus.COMPLETED),
    (TaskStatus.READY, TaskStatus.RUNNING),
    (TaskStatus.RETRY_SCHEDULED, TaskStatus.CLAIMED),
])
def test_illegal_transitions(src, dst):
    with pytest.raises(InvalidTransition):
        _task(status=src).transition(dst, worker_id="w1", lease_until=NOW)


def test_retries_exhausted_go_to_dead_letter():
    task = _task()
    for attempt in range(1, 4):
        task = task.transition(TaskStatus.CLAIMED, worker_id=f"w{attempt}", lease_until=NOW)
        task = task.transition(TaskStatus.LEASE_EXPIRED, error="heartbeat lost")
        if attempt < 3:
            task = task.transition(TaskStatus.RETRY_SCHEDULED).transition(TaskStatus.READY)
    assert task.attempt == 3
    with pytest.raises(InvalidTransition, match="DEAD_LETTER"):
        task.transition(TaskStatus.RETRY_SCHEDULED)
    task = task.transition(TaskStatus.DEAD_LETTER)
    assert task.is_terminal and task.last_error == "heartbeat lost"


def test_cancel_from_non_terminal_only():
    assert _task().transition(TaskStatus.CANCELLED).status is TaskStatus.CANCELLED
    with pytest.raises(InvalidTransition):
        _task(status=TaskStatus.CANCELLED).transition(TaskStatus.CANCELLED)


def test_task_invariants():
    with pytest.raises(ValidationError):
        _task(capability=None)                                # 取证任务缺能力
    with pytest.raises(ValidationError):
        _task(kind=TaskKind.PLANNING)                         # 规划任务带能力
    with pytest.raises(ValidationError):
        _task(status=TaskStatus.RUNNING)                      # 运行中却没有租约
    with pytest.raises(ValidationError):
        _task(depends_on=("task-1",))


# ---------------------------------------------------------------- 冻结回放样例

def test_all_fixtures_load():
    fixtures = iter_fixtures()
    synthetic = [f.meta.fixture_id for f in fixtures if f.meta.data_origin == "synthetic"]
    assert synthetic == ["dv-p1-canary-config-event", "dv-p2-alert-false-positive-event",
                         "dv-p2-cache-config-region-event", "p0-groupbuy-order-create", "p1-payment-callback-dependency",
                         "p2-coupon-redeem-insufficient", "p2-search-node-disk-pressure"]
    public = [f for f in fixtures if f.meta.data_origin == "public_dataset"]
    assert len(public) == 14
    for f in public:
        assert f.meta.source and f.meta.license and f.meta.citation
        # 只提交派生摘要：样例目录里不能有原始遥测文件
        assert sorted(p.name for p in (FIXTURE_ROOT / f.meta.fixture_id).iterdir()) == ["fixture.json"]


def test_public_dataset_fixture_requires_attribution():
    from app.contracts.replay import FixtureMeta
    base = dict(fixture_id="x", version="1", description="d", config_version="1", frozen_at="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="source、license 和 citation"):
        FixtureMeta(data_origin="public_dataset", **base)
    with pytest.raises(ValueError):
        FixtureMeta(data_origin="production", **base)


def test_p0_fixture_contents():
    fx = load_fixture(P0_FIXTURE)
    assert fx.alert.priority.value == "P0" and fx.alert.alert_type.value == "PROBLEM"
    assert fx.meta.data_origin == "synthetic"
    # 注入的故障：一条超时返回
    failed = failed_observations(fx)
    assert [o.error_code for o in failed] == ["TOOL_TIMEOUT"]
    # 参考答案只确认一个根因，网关与库存服务被排除
    statuses = {h.id: h.status.value for h in fx.expected.golden_artifact.hypotheses}
    assert statuses == {"hyp_release_timeout": "CONFIRMED", "hyp_inventory_degraded": "RULED_OUT", "hyp_gateway_fault": "RULED_OUT"}


def test_lookup_matches_arg_subset_and_ignores_extra_args():
    fx = load_fixture(P0_FIXTURE)
    obs = fx.lookup("elasticsearch.aggregate_errors", {"service": "groupbuy-order-service", "limit": 200})
    assert obs and obs.evidence[0].evidence_id == "log_cluster_inv_timeout"
    assert fx.lookup("host.read_metrics", {"host": "groupbuy-order-v2-7d4c6f8b9c-r9x4q"}).status is ObservationStatus.TIMEOUT
    assert fx.lookup("elasticsearch.aggregate_errors", {"service": "other"}) is None
    assert fx.lookup("unknown.tool", {}) is None


def _mutated(mutator):
    data = load_fixture(P0_FIXTURE).model_dump(mode="json")
    mutator(data)
    return data


def test_lookup_ambiguity_is_an_error():
    def dup(d):
        resp = d["tool_responses"][0]
        clone = {**resp, "observation": {**resp["observation"], "evidence": []}}
        d["tool_responses"].append(clone)
    fx = ReplayFixture.model_validate(_mutated(dup))
    with pytest.raises(AmbiguousFrozenResponse):
        fx.lookup("metrics.query_range", {"service": "groupbuy-order-service", "metric": "http_5xx_ratio"})


@pytest.mark.parametrize("mutator,message", [
    (lambda d: d["expected"]["required_evidence_ids"].append("ev_not_exist"), "不存在"),
    (lambda d: d["expected"]["golden_artifact"]["evidence_refs"][0].update(kind="logs"), "类型不一致"),
    (lambda d: d["tool_responses"][1]["observation"]["evidence"][0].update(evidence_id="met_5xx_rate"), "重复"),
    (lambda d: d["expected"]["forbidden_tools"].append("metrics.query_range"), "禁用工具"),
    (lambda d: d["expected"]["golden_artifact"]["hypotheses"][2].update(status="LIKELY"), "prod-gw"),
    (lambda d: d["meta"].update(data_origin="production"), "synthetic"),
])
def test_fixture_consistency_checks(mutator, message):
    with pytest.raises(ValidationError, match=message):
        ReplayFixture.model_validate(_mutated(mutator))
