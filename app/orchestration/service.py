"""把新编排层接到告警接入链路：Webhook / Prometheus 告警落库后，在这里开 Incident 并由后台线程推进。

组成：
- snapshot_from_event：把旧接入层的 AlertEvent 归一化成编排层的 AlertSnapshot（冻结快照）；
- OrchestrationService：开 Incident（幂等）、后台推进（1 个编排线程 + N 个 Worker 线程）、重启后恢复未结束的 Incident；
- UnconnectedRuntime：生产环境还没有接入真实的日志 / 指标 / 调用链数据源时使用，所有工具返回 TOOL_NOT_CONNECTED，
  Agent 只能如实报告缺口——宁可升级人工，也不在没有证据时下结论；
- replay 模式：用冻结样例当数据源，演示或联调时从 Webhook 走完整条链路。

接入失败不能影响告警落库：调用方必须捕获 submit 的异常。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from app.contracts.common import AlertType, Severity
from app.contracts.observation import Observation, ObservationStatus
from app.contracts.replay import AlertSnapshot, load_fixture
from app.contracts.task import TaskStatus
from app.orchestration.queue import SLOT_PRIORITIES, MemoryTaskQueue
from app.orchestration.recovery import RecoveryJob
from app.orchestration.runtime import ReplayRuntime, Runtime, _failure
from app.orchestration.store import MemoryRunStore, RunStore
from app.orchestration.worker import Worker
from app.orchestration.workflow import AUTO_STATUSES, IncidentOrchestrator, LoopFactory

logger = logging.getLogger(__name__)

TERMINAL_TASKS = frozenset({TaskStatus.ARTIFACT_PUBLISHED, TaskStatus.COMPLETED, TaskStatus.DEAD_LETTER,
                            TaskStatus.CANCELLED})
IMPACT_KEYS = ("error_rate", "request_rate", "duration", "affected_region", "success_rate", "latency")
_ID_SAFE = re.compile(r"[^a-z0-9\-]+")


class UnconnectedRuntime:
    """真实数据源未接入时的 Runtime：所有只读工具都返回明确的“未接入”，不伪造任何证据。"""

    def execute(self, tool: str, args: dict[str, Any]) -> Observation:
        return _failure(tool, ObservationStatus.ERROR, "TOOL_NOT_CONNECTED",
                        f"{tool} 尚未接入真实数据源，无法取证")


def _split(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return tuple(dict.fromkeys(s.strip() for s in map(str, items) if s.strip()))


def snapshot_from_event(*, event_id: int, incident_id: int | None, title: str, labels: dict[str, Any],
                        annotations: dict[str, Any], severity: str, alert_type: str, starts_at: datetime | None,
                        default_tenant: str, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
                        ) -> AlertSnapshot:
    """旧接入层同一指纹的告警会聚合到同一个事件（incident_id），这里用它做幂等键：
    同一事件反复触发只会对应一个编排 Incident。"""
    def first(*keys: str, source: dict[str, Any] = labels) -> str:
        return next((str(source[k]).strip() for k in keys if str(source.get(k) or "").strip()), "")

    key = f"inc{incident_id}" if incident_id is not None else f"evt{event_id}"
    occurred = starts_at or now()
    if occurred.tzinfo is None:
        occurred = occurred.replace(tzinfo=timezone.utc)
    impact = {k: str(annotations[k]) for k in IMPACT_KEYS if str(annotations.get(k) or "").strip()}
    return AlertSnapshot(
        alert_id=_ID_SAFE.sub("-", f"alt-{key}".lower()),
        occurred_at=occurred,
        tenant_id=first("tenant", "tenant_id") or default_tenant,
        environment=first("env", "environment") or "production",
        priority=Severity(severity),
        alert_type=AlertType(alert_type),
        alert_name=first("alertname", "alert_name") or title[:64],
        title=title,
        service_id=first("service", "service_id", "app", "job") or "unknown-service",
        api=first("api", "endpoint") or first("api", source=annotations),
        problem_hosts=_split(labels.get("problem_hosts") or labels.get("pod") or labels.get("instance")),
        event_hosts=_split(labels.get("event_hosts") or labels.get("gateway")),
        change_ids=_split(labels.get("change_ids") or labels.get("change_id")
                          or annotations.get("change_ids") or annotations.get("change_id")),
        impact=impact,
    )


class OrchestrationService:
    def __init__(self, orchestrator: IncidentOrchestrator, workers: list[Worker], *, recovery: RecoveryJob | None = None,
                 poll_seconds: float = 1.0, recovery_every: int = 30):
        self.orchestrator = orchestrator
        self.store: RunStore = orchestrator.store
        self.workers = workers
        self.recovery = recovery
        self.poll_seconds = poll_seconds
        self.recovery_every = recovery_every
        self._active: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # ------------------------------------------------------------ 入口

    def submit(self, snapshot: AlertSnapshot) -> str:
        incident_id = self.orchestrator.open_incident(snapshot)  # 幂等：同一快照重复提交返回同一个 Incident
        with self._lock:
            self._active.add(incident_id)
        return incident_id

    def active(self) -> list[str]:
        with self._lock:
            return sorted(self._active)

    def resume_unfinished(self) -> int:
        """重启后：有未结束任务的 Incident 重新纳入推进（任务本身由 RecoveryJob 按租约恢复）。"""
        open_statuses = set(TaskStatus) - TERMINAL_TASKS
        ids = {t.incident_id for t in self.store.tasks_with_status(open_statuses)}
        with self._lock:
            self._active |= ids
        return len(ids)

    # ------------------------------------------------------------ 推进

    def tick(self) -> None:
        """推进一次所有进行中的 Incident；收敛、升级或等待审批的移出推进集合。"""
        for incident_id in self.active():
            try:
                report = self.orchestrator.advance(incident_id)
            except Exception:  # 单个 Incident 出错不能拖垮其他 Incident
                logger.exception("推进 Incident 失败 incident=%s", incident_id)
                continue
            if report.status not in AUTO_STATUSES:
                with self._lock:
                    self._active.discard(incident_id)

    def run_until_settled(self, incident_id: str, *, max_iterations: int = 50) -> None:
        """同步推进到收敛（测试和脚本用）。"""
        for _ in range(max_iterations):
            self.tick()
            progressed = False
            for worker in self.workers:
                while worker.run_once() is not None:
                    progressed = True
            self.tick()
            if incident_id not in self.active() or not progressed:
                break

    def start(self) -> None:
        self.resume_unfinished()
        self._stop.clear()
        self._threads = [threading.Thread(target=self._coordinate, name="orch-coordinator", daemon=True)]
        self._threads += [threading.Thread(target=self._work, args=(w,), name=f"orch-{w.worker_id}", daemon=True)
                          for w in self.workers]
        for t in self._threads:
            t.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout)

    def _coordinate(self) -> None:
        rounds = 0
        while not self._stop.is_set():
            self.tick()
            rounds += 1
            if self.recovery is not None and rounds % self.recovery_every == 0:
                try:
                    self.recovery.run_once()
                except Exception:
                    logger.exception("RecoveryJob 失败")
            self._stop.wait(self.poll_seconds)

    def _work(self, worker: Worker) -> None:
        while not self._stop.is_set():
            try:
                if worker.run_once() is None:
                    self._stop.wait(self.poll_seconds)
            except Exception:
                logger.exception("Worker 处理任务失败 worker=%s", worker.worker_id)
                self._stop.wait(self.poll_seconds)

    # ------------------------------------------------------------ 查询

    def describe(self, incident_id: str) -> dict[str, Any]:
        incident = self.store.get_incident(incident_id)
        decisions = self.store.decisions_for(incident_id)
        conclusion = next((d for d in decisions if d.kind.value == "CONCLUDE"), None)
        report = (self.store.get_artifact_by_id(conclusion.report_artifact_id)
                  if conclusion and conclusion.report_artifact_id else None)
        return {
            "incidentId": incident_id,
            "status": incident.status.value,
            "statusReason": incident.status_reason,
            "alert": json.loads(incident.alert.model_dump_json()),
            "tasks": [{"taskId": t.task_id, "kind": t.kind.value, "status": t.status.value,
                       "lastError": t.last_error} for t in self.store.tasks_for_incident(incident_id)],
            "decisions": [{"kind": d.kind.value, "producer": d.producer_agent, "rationale": d.rationale}
                          for d in decisions],
            "report": json.loads(report.model_dump_json()) if report else None,
        }


def build_service(*, store: RunStore, queue, runtime_factory: Callable[[], Runtime], loop_factory: LoopFactory,
                  workers: int = 2, poll_seconds: float = 1.0) -> OrchestrationService:
    orchestrator = IncidentOrchestrator(store, queue)
    resolver = orchestrator.resolver(loop_factory)
    pool = [Worker(f"orch-w{i}", queue=queue, store=store, runtime=runtime_factory(), resolver=resolver,
                   priorities=SLOT_PRIORITIES[Severity.P3]) for i in range(workers)]
    return OrchestrationService(orchestrator, pool, recovery=RecoveryJob(store, queue), poll_seconds=poll_seconds)


def build_from_settings(settings) -> OrchestrationService:
    """生产装配：MySQL 存储 + Redis 队列 + DeepSeek；数据源按 orchestration_runtime 选择。"""
    import redis

    from app.core.database import engine
    from app.orchestration.llm import DeepSeekClient, UsageMeter, deepseek_loop_factory
    from app.orchestration.queue import RedisTaskQueue
    from app.orchestration.sql_store import SqlRunStore

    store = SqlRunStore(engine)
    store.create_schema()
    queue = (RedisTaskQueue(redis.Redis.from_url(settings.redis_url))
             if settings.orchestration_queue == "redis" else MemoryTaskQueue(lambda: datetime.now(timezone.utc)))
    if settings.orchestration_runtime == "replay":
        fixture = load_fixture(settings.orchestration_replay_fixture)
        runtime_factory: Callable[[], Runtime] = lambda: ReplayRuntime(fixture)
    else:
        runtime_factory = UnconnectedRuntime
    loop_factory = deepseek_loop_factory(DeepSeekClient(settings, meter=UsageMeter()), settings)
    return build_service(store=store, queue=queue, runtime_factory=runtime_factory, loop_factory=loop_factory,
                         workers=settings.orchestration_workers)


__all__ = ["OrchestrationService", "UnconnectedRuntime", "build_from_settings", "build_service",
           "snapshot_from_event", "MemoryRunStore"]
