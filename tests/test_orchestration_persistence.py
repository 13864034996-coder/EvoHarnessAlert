"""第 3 步：持久化、fencing、Redis 优先级队列与租约、Worker 掉线恢复。

存储测试在 memory / sqlite / mysql 三种实现上各跑一遍（mysql 需要 TEST_DATABASE_URL）；
队列测试在 memory / redis 上各跑一遍（redis 需要 TEST_REDIS_URL）。
"""
import os
import threading
import time
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import create_engine

from app.contracts import ActionProposal, Severity, TaskStatus
from app.contracts.observation import ObservationStatus
from app.orchestration import (
    PROBLEM_ALERT_SKILL,
    SLOT_PRIORITIES,
    AgentHarness,
    Claim,
    MemoryRunStore,
    MemoryTaskQueue,
    OutcomeStatus,
    RecoveryJob,
    ReplayRuntime,
    ScriptedLoop,
    StaleFence,
    TaskAssignment,
    TraceEventType,
    Worker,
    evaluate,
    run_fixture,
    submit_task,
    task_for_fixture,
)
from app.orchestration.harness import _AlwaysHeld
from app.orchestration.queue import QueueClaim
from app.orchestration.sql_store import SqlRunStore
from app.orchestration.store import ArtifactConflict, Checkpoint, CheckpointEvent
from test_orchestration import FIXTURE, ROUND_1, ROUND_2, FakeClock, golden_draft, publish, tools

LEASE_MS = 90_000


class WorkerKilled(BaseException):
    """模拟进程被强杀：不是 Exception，Harness 和 Worker 都不会捕获，也不会释放租约。"""


def killer(ctx):
    raise WorkerKilled()


# ---------------------------------------------------------------- fixtures

@pytest.fixture(params=["memory", "sqlite", "mysql"])
def store(request, tmp_path):
    kind = request.param
    if kind == "memory":
        yield MemoryRunStore()
        return
    if kind == "sqlite":
        url = f"sqlite:///{tmp_path / 'orch.sqlite3'}"
    else:
        url = os.getenv("TEST_DATABASE_URL")
        if not url or not url.startswith("mysql"):
            pytest.skip("未配置 MySQL TEST_DATABASE_URL")
    engine = create_engine(url, pool_pre_ping=True)
    sql = SqlRunStore(engine)
    sql.drop_schema()
    sql.create_schema()
    yield sql
    sql.drop_schema()
    engine.dispose()


@pytest.fixture()
def redis_client():
    import redis

    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("未配置 TEST_REDIS_URL")
    client = redis.Redis.from_url(url)
    try:
        client.ping()
    except redis.RedisError as exc:
        pytest.skip(f"Redis 不可用: {exc}")
    yield client
    client.close()


@pytest.fixture()
def redis_queue(redis_client):
    from app.orchestration import RedisTaskQueue

    prefix = f"evotest:{uuid.uuid4().hex[:8]}:{{orch}}"
    yield RedisTaskQueue(redis_client, prefix=prefix)
    keys = list(redis_client.scan_iter(match=f"{prefix}*"))
    if keys:
        redis_client.delete(*keys)


class QueueEnv:
    """把内存队列和 Redis 队列统一成一个接口；wait 分别用假时钟或真实等待。"""

    def __init__(self, queue, clock, wait):
        self.queue, self.clock, self.wait = queue, clock, wait


@pytest.fixture(params=["memory", "redis"])
def qenv(request):
    if request.param == "memory":
        clock = FakeClock()
        return QueueEnv(MemoryTaskQueue(clock), clock, lambda ms: clock.advance(ms / 1000))
    queue = request.getfixturevalue("redis_queue")
    return QueueEnv(queue, FakeClock(), lambda ms: time.sleep(ms / 1000))


def new_task(clock, task_id="task-1", priority="P0"):
    task = task_for_fixture(FIXTURE, now=clock())
    return task.model_copy(update={"task_id": task_id, "priority": Severity(priority),
                                   "idempotency_key": f"idem-{task_id}"})


def claim_first(store, task, fence, clock):
    claimed = task.transition(TaskStatus.CLAIMED, worker_id="w1", lease_until=clock() + timedelta(seconds=90))
    store.save_task(claimed, fence=fence, takeover=True, expect=frozenset({TaskStatus.READY}))
    return claimed


def checkpoint(task, clock, event=CheckpointEvent.TASK_CLAIMED, **kw):
    return Checkpoint(task=task, event=event, step=1, context_version="ctx", evidence_ids=(),
                      usage={"model_calls": 0, "repair_calls": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0},
                      at=clock(), **kw)


# ---------------------------------------------------------------- 存储与 fencing

def test_fencing_rejects_stale_writers(store):
    clock = FakeClock()
    task = new_task(clock)
    store.create_task(task)
    a = claim_first(store, task, fence=5, clock=clock)

    with pytest.raises(StaleFence):          # 同一 fence 不能重复接管
        store.save_task(a, fence=5, takeover=True)
    with pytest.raises(StaleFence):          # 旧 fence 不能写
        store.save_task(a, fence=4)

    expired = a.transition(TaskStatus.LEASE_EXPIRED)
    store.save_task(expired, fence=7, takeover=True, expect=frozenset({TaskStatus.CLAIMED, TaskStatus.RUNNING}))

    running = a.transition(TaskStatus.RUNNING, worker_id="w1")
    with pytest.raises(StaleFence):
        store.save_task(running, fence=5)
    with pytest.raises(StaleFence):
        store.append_trace(task=a, fence=5, at=clock(), step=1, event=TraceEventType.MODEL_DECISION, payload={})
    with pytest.raises(StaleFence):
        store.save_checkpoint(checkpoint(a, clock), fence=5)
    assert store.get_task(task.task_id).status is TaskStatus.LEASE_EXPIRED


def test_takeover_requires_expected_status(store):
    clock = FakeClock()
    task = new_task(clock)
    store.create_task(task)
    claim_first(store, task, fence=1, clock=clock)
    with pytest.raises(StaleFence):  # 已被认领，不能再按 READY 接管
        claim_first(store, task, fence=2, clock=clock)


def test_saving_unchanged_task_is_not_reported_as_stale(store):
    # MySQL 默认返回“实际改变的行数”；值不变时若为 0 会被误判为 StaleFence。
    clock = FakeClock()
    task = new_task(clock)
    store.create_task(task)
    claimed = claim_first(store, task, fence=3, clock=clock)
    store.save_task(claimed, fence=3)
    store.save_task(claimed, fence=3)
    assert store.get_task(task.task_id) == claimed


def test_trace_seq_is_per_task_and_roundtrips(store):
    clock = FakeClock()
    t1, t2 = new_task(clock, "task-a"), new_task(clock, "task-b")
    for t in (t1, t2):
        store.create_task(t)
    c1, c2 = claim_first(store, t1, 1, clock), claim_first(store, t2, 2, clock)
    for i in range(3):
        store.append_trace(task=c1, fence=1, at=clock(), step=i, event=TraceEventType.MODEL_DECISION, payload={"说明": f"第{i}步"})
        store.append_trace(task=c2, fence=2, at=clock(), step=i, event=TraceEventType.TOOL_EXECUTED, payload={"i": i})
    events = store.trace_for("task-a")
    assert [e.seq for e in events] == [1, 2, 3]
    assert events[2].payload == {"说明": "第2步"} and events[0].attempt == 1
    assert [e.seq for e in store.trace_for("task-b")] == [1, 2, 3]


def test_checkpoint_roundtrip_keeps_observation(store):
    clock = FakeClock()
    task = new_task(clock)
    store.create_task(task)
    claimed = claim_first(store, task, 1, clock)
    obs = FIXTURE.lookup("elasticsearch.aggregate_errors", {"service": "groupbuy-order-service"})
    cp = checkpoint(claimed, clock, CheckpointEvent.TOOL_CALL_COMPLETED, tool="elasticsearch.aggregate_errors",
                    tool_args={"service": "groupbuy-order-service", "limit": 200}, observation=obs)
    store.save_checkpoint(cp, fence=1)
    (loaded,) = store.checkpoints(task.task_id)
    assert loaded.observation == obs and loaded.tool_args == cp.tool_args and loaded.task == claimed


def test_publish_is_atomic_and_idempotent(store):
    clock = FakeClock()
    result = run_fixture(FIXTURE, ScriptedLoop([ROUND_1, ROUND_2, publish(golden_draft())]), clock=clock)
    artifact = result.outcome.artifact

    task = new_task(clock, artifact.task_id)
    store.create_task(task)
    running = claim_first(store, task, 1, clock).transition(TaskStatus.RUNNING, worker_id="w1")
    store.save_task(running, fence=1)
    published = running.transition(TaskStatus.ARTIFACT_PUBLISHED)
    cp = checkpoint(published, clock, CheckpointEvent.ARTIFACT_PUBLISHED, artifact_id=artifact.artifact_id)

    store.publish_artifact(artifact, published, cp, fence=1)
    store.publish_artifact(artifact, published, cp, fence=1)  # 同键同内容：幂等
    assert store.get_artifact(artifact.publish_key) == artifact

    before = len(store.checkpoints(task.task_id))
    changed = artifact.model_copy(update={"confidence": 0.1})
    with pytest.raises(ArtifactConflict):
        store.publish_artifact(changed, published, cp, fence=1)
    assert len(store.checkpoints(task.task_id)) == before  # 冲突时整个事务回滚
    with pytest.raises(StaleFence):
        store.publish_artifact(artifact, published, cp, fence=2)


def test_p0_replay_passes_on_every_store(store):
    result = run_fixture(FIXTURE, ScriptedLoop([ROUND_1, ROUND_2, publish(golden_draft())]), clock=FakeClock(), store=store)
    assert result.report.passed, result.report.failed
    assert store.get_task(result.outcome.task.task_id).status is TaskStatus.ARTIFACT_PUBLISHED
    assert store.get_artifact(result.outcome.artifact.publish_key) == result.outcome.artifact


# ---------------------------------------------------------------- Worker / Recovery（内存队列 + 各种存储）

class Env:
    def __init__(self, store, clock=None, queue=None):
        self.clock = clock or FakeClock()
        self.store = store
        self.queue = queue or MemoryTaskQueue(self.clock)
        self.recovery = RecoveryJob(store, self.queue, clock=self.clock)

    def worker(self, name, steps, *, priorities=SLOT_PRIORITIES[Severity.P3], lease_ms=LEASE_MS, heartbeat_seconds=30):
        runtime = ReplayRuntime(FIXTURE)
        loop = ScriptedLoop(steps)
        worker = Worker(name, queue=self.queue, store=self.store, runtime=runtime,
                        resolver=lambda task: TaskAssignment(FIXTURE.alert, PROBLEM_ALERT_SKILL, loop),
                        priorities=priorities, lease_ms=lease_ms, heartbeat_seconds=heartbeat_seconds, clock=self.clock)
        return worker, runtime

    def submit(self, task_id="task-1", priority="P0"):
        task = new_task(self.clock, task_id, priority)
        submit_task(self.store, self.queue, task, now=self.clock())
        return task


def kinds(store, task_id):
    return [e.event for e in store.trace_for(task_id)]


def test_worker_killed_then_recovered_and_resumed(store):
    env = Env(store)
    task = env.submit()
    worker_a, runtime_a = env.worker("worker-a", [ROUND_1, killer])
    with pytest.raises(WorkerKilled):
        worker_a.run_once()
    assert store.get_task(task.task_id).status is TaskStatus.RUNNING
    assert len(runtime_a.executed) == 6

    # 租约还没过期：不能回收
    assert env.recovery.run_once().expired == []

    env.clock.advance(91)
    report = env.recovery.run_once()
    assert report.expired == [task.task_id] and report.requeued_after_expiry == [task.task_id]
    assert store.get_task(task.task_id).status is TaskStatus.READY

    worker_b, runtime_b = env.worker("worker-b", [ROUND_2, publish(golden_draft())])
    result = worker_b.run_once()
    outcome = result.outcome
    assert outcome.status is OutcomeStatus.PUBLISHED and outcome.resumed
    assert outcome.task.attempt == 2
    assert len(runtime_b.executed) == 6                       # 第一轮的 6 次调用没有重做
    assert (outcome.usage.model_calls, outcome.usage.tool_calls) == (3, 12)  # 预算跨尝试累计

    report = evaluate(FIXTURE, outcome, store.trace_for(task.task_id))
    assert report.passed, report.failed
    events = kinds(store, task.task_id)
    assert events.count(TraceEventType.TASK_CLAIMED) == 2
    assert TraceEventType.LEASE_EXPIRED in events and TraceEventType.RETRY_SCHEDULED in events


def test_resumed_worker_reuses_successful_tool_results(store):
    env = Env(store)
    task = env.submit()
    worker_a, _ = env.worker("worker-a", [ROUND_1, killer])
    with pytest.raises(WorkerKilled):
        worker_a.run_once()
    env.clock.advance(91)
    env.recovery.run_once()

    # 新 Worker 的模型不知道之前做过什么，重新请求了第一轮的全部工具
    everything = tools(*ROUND_1.actions, *ROUND_2.actions)
    worker_b, runtime_b = env.worker("worker-b", [everything, publish(golden_draft())])
    outcome = worker_b.run_once().outcome
    assert outcome.status is OutcomeStatus.PUBLISHED
    assert len(runtime_b.executed) == 6
    assert kinds(store, task.task_id).count(TraceEventType.TOOL_REUSED) == 6
    assert evaluate(FIXTURE, outcome, store.trace_for(task.task_id)).passed


def test_stale_worker_is_fenced_out(store):
    env = Env(store)
    task = env.submit()
    worker_b, _ = env.worker("worker-b", [ROUND_1, ROUND_2, publish(golden_draft())])
    seen = {}

    def stall(ctx):
        # worker-a 卡住超过租约：恢复任务回收，worker-b 接手并完成
        env.clock.advance(91)
        seen["recovery"] = env.recovery.run_once()
        seen["b"] = worker_b.run_once()
        return ROUND_2

    worker_a, runtime_a = env.worker("worker-a", [stall])
    result_a = worker_a.run_once()

    assert result_a.outcome.status is OutcomeStatus.LEASE_LOST
    assert runtime_a.executed == []
    assert seen["b"].outcome.status is OutcomeStatus.PUBLISHED
    final = store.get_task(task.task_id)
    assert final.status is TaskStatus.ARTIFACT_PUBLISHED and final.attempt == 2


def test_fence_protects_even_if_lease_check_is_broken(store):
    """即使续租检查失效（例如 Redis 主从切换丢了租约），过期的 fence 仍然写不进去。"""
    env = Env(store)
    task = env.submit()
    stale_fence = env.queue.next_fence()
    harness = AgentHarness(ReplayRuntime(FIXTURE), store=store, clock=env.clock, worker_id="worker-a")

    def stall(ctx):
        env.clock.advance(91)
        env.queue.flush()  # 租约记录丢失
        env.recovery.run_once()
        env.worker("worker-b", [ROUND_1, ROUND_2, publish(golden_draft())])[0].run_once()
        return ROUND_2

    claim = Claim("worker-a", stale_fence, env.clock() + timedelta(seconds=90))
    outcome = harness.run_task(store.get_task(task.task_id), FIXTURE.alert, PROBLEM_ALERT_SKILL,
                               ScriptedLoop([stall]), claim=claim, lease=_AlwaysHeld())
    assert outcome.status is OutcomeStatus.LEASE_LOST
    assert store.get_task(task.task_id).status is TaskStatus.ARTIFACT_PUBLISHED


def test_retryable_failures_retry_then_dead_letter(store):
    env = Env(store)
    task = env.submit()

    def boom(ctx):
        raise RuntimeError("模型 API 503")

    statuses = []
    for i in range(3):
        result = env.worker(f"w{i}", [boom])[0].run_once()
        statuses.append((result.final_status, result.outcome.task.attempt))
    assert statuses == [(TaskStatus.READY, 1), (TaskStatus.READY, 2), (TaskStatus.DEAD_LETTER, 3)]
    assert env.queue.queued_ids() == set()
    assert kinds(store, task.task_id)[-1] is TraceEventType.DEAD_LETTERED


def test_non_retryable_failure_goes_straight_to_dead_letter(store):
    env = Env(store)
    env.submit()
    bad = golden_draft(facts=[{"statement": "x", "evidence_ids": ["nope_1"]}])
    result = env.worker("w", [ROUND_1, publish(bad), publish(bad)])[0].run_once()
    assert result.outcome.failure_code == "ARTIFACT_INVALID"
    assert result.final_status is TaskStatus.DEAD_LETTER


def test_stale_queue_entry_is_skipped(store):
    env = Env(store)
    task = env.submit()
    env.worker("w1", [ROUND_1, ROUND_2, publish(golden_draft())])[0].run_once()
    env.queue.enqueue(task.task_id, Severity.P0, 0)  # 例如恢复任务和正常入队重复了
    result = env.worker("w2", [])[0].run_once()
    assert result.outcome is None and "陈旧" in result.skipped_reason
    assert store.get_task(task.task_id).status is TaskStatus.ARTIFACT_PUBLISHED


def test_recovery_rebuilds_queue_after_redis_loss(store):
    env = Env(store)
    for task_id, prio in [("t-p3", "P3"), ("t-p1", "P1"), ("t-p0", "P0")]:
        env.submit(task_id, prio)
    env.queue.flush()
    assert env.queue.queued_ids() == set()
    report = env.recovery.run_once()
    assert sorted(report.rebuilt) == ["t-p0", "t-p1", "t-p3"]
    assert env.queue.claim("w", SLOT_PRIORITIES[Severity.P3], LEASE_MS).task_id == "t-p0"


def test_recovery_trusts_live_redis_lease_over_stale_db_lease(store):
    env = Env(store)
    task = env.submit()
    with pytest.raises(WorkerKilled):
        env.worker("worker-a", [ROUND_1, killer])[0].run_once()
    holder = env.queue.lease_holder(task.task_id)
    worker_id, fence = holder.split("|")
    claim = QueueClaim(task.task_id, worker_id, int(fence), "ready:P0")
    env.clock.advance(80)
    assert env.queue.renew(claim, 60_000)  # Redis 侧心跳刚续过：Worker 还活着
    env.clock.advance(11)                  # MySQL 的 lease_until 已经过期，但 Redis 租约仍有效
    report = env.recovery.run_once()
    assert report.expired == [] and report.skipped_live_lease == [task.task_id]


def test_long_running_worker_pushes_db_lease_forward(store):
    env = Env(store)
    task = env.submit()

    def slow(ctx):
        env.clock.advance(40)  # 超过 30 秒心跳间隔
        return ROUND_1

    env.worker("w", [slow, ROUND_2, publish(golden_draft())])[0].run_once()
    claims = [c for c in store.checkpoints(task.task_id) if c.event is CheckpointEvent.TASK_CLAIMED]
    first_lease = claims[0].task.lease_until
    later = [c.task.lease_until for c in store.checkpoints(task.task_id)
             if c.event is CheckpointEvent.TOOL_CALL_COMPLETED]
    assert max(later) > first_lease


# ---------------------------------------------------------------- 队列（memory / redis）

def test_priority_beats_arrival_and_fifo_within_priority(qenv):
    q = qenv.queue
    q.enqueue("p3-early", Severity.P3, 1)
    q.enqueue("p1-b", Severity.P1, 20)
    q.enqueue("p1-a", Severity.P1, 10)
    q.enqueue("p0-late", Severity.P0, 999)
    assert not q.enqueue("p1-a", Severity.P1, 5)  # 重复入队不改变排队位置
    order = [q.claim("w", SLOT_PRIORITIES[Severity.P3], LEASE_MS).task_id for _ in range(4)]
    assert order == ["p0-late", "p1-a", "p1-b", "p3-early"]
    assert q.claim("w", SLOT_PRIORITIES[Severity.P3], LEASE_MS) is None


def test_reserved_slots(qenv):
    q = qenv.queue
    q.enqueue("p1", Severity.P1, 1)
    q.enqueue("p3", Severity.P3, 1)
    assert q.claim("p0-slot", SLOT_PRIORITIES[Severity.P0], LEASE_MS) is None   # P0 槽不接低优先级
    assert q.claim("p2-slot", SLOT_PRIORITIES[Severity.P2], LEASE_MS).task_id == "p1"
    assert q.claim("p2-slot", SLOT_PRIORITIES[Severity.P2], LEASE_MS) is None   # P3 只能用 P3 槽
    assert q.claim("p3-slot", SLOT_PRIORITIES[Severity.P3], LEASE_MS).task_id == "p3"


def test_lease_renew_release_and_expiry(qenv):
    q = qenv.queue
    q.enqueue("t", Severity.P0, 1)
    claim = q.claim("w1", [Severity.P0], 200)
    impostor = type(claim)(claim.task_id, "w2", claim.fence + 100, claim.queue)
    assert not q.renew(impostor, 200) and not q.release(impostor)
    assert q.renew(claim, 200)
    assert q.lease_holder("t") == claim.lease_value
    qenv.wait(400)
    assert q.lease_holder("t") is None and not q.renew(claim, 200)


def test_claim_skips_entries_whose_lease_is_still_held(qenv):
    q = qenv.queue
    q.enqueue("t", Severity.P0, 1)
    first = q.claim("w1", [Severity.P0], LEASE_MS)
    q.enqueue("t", Severity.P0, 2)       # 陈旧的重复入队
    q.enqueue("other", Severity.P0, 3)
    second = q.claim("w2", [Severity.P0], LEASE_MS)
    assert second.task_id == "other" and q.lease_holder("t") == first.lease_value
    assert second.fence > first.fence


def test_concurrent_claims_never_double_claim(redis_queue):
    q = redis_queue
    total = 300
    for i in range(total):
        q.enqueue(f"t{i:03d}", list(Severity)[i % 4], i)
    claimed, lock = [], threading.Lock()

    def worker(n):
        while True:
            c = q.claim(f"w{n}", SLOT_PRIORITIES[Severity.P3], LEASE_MS)
            if c is None:
                return
            with lock:
                claimed.append(c)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ids = [c.task_id for c in claimed]
    assert len(ids) == total and len(set(ids)) == total
    assert len({c.fence for c in claimed}) == total


# ---------------------------------------------------------------- 端到端：真实 Redis + 存储 + 真实时钟

def test_end_to_end_kill_and_resume_on_redis(store, redis_queue):
    from datetime import datetime, timezone

    def clock():
        return datetime.now(timezone.utc)

    env = Env(store, clock=clock, queue=redis_queue)
    task = env.submit()
    worker_a, _ = env.worker("worker-a", [ROUND_1, killer], lease_ms=300)
    with pytest.raises(WorkerKilled):
        worker_a.run_once()
    assert redis_queue.lease_holder(task.task_id) is not None
    time.sleep(0.5)  # 等 Redis 租约和数据库 lease_until 都过期
    report = env.recovery.run_once()
    assert report.expired == [task.task_id]

    worker_b, runtime_b = env.worker("worker-b", [ROUND_2, publish(golden_draft())], lease_ms=5_000)
    outcome = worker_b.run_once().outcome
    assert outcome.status is OutcomeStatus.PUBLISHED and len(runtime_b.executed) == 6
    assert evaluate(FIXTURE, outcome, store.trace_for(task.task_id)).passed
    assert redis_queue.lease_holder(task.task_id) is None
