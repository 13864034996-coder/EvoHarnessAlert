"""Webhook → 新编排层：告警快照归一化、Incident 幂等、后台推进、接入失败隔离。"""
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.contracts.observation import ObservationStatus
from app.orchestration import MemoryRunStore, MemoryTaskQueue, ReplayRuntime
from app.orchestration.service import UnconnectedRuntime, build_service, snapshot_from_event
from test_fixture_suite import RuleFollowingAgents
from test_orchestration import FIXTURE

P0 = FIXTURE.alert
LABELS = {"service": P0.service_id, "tenant": P0.tenant_id, "env": "production", "alertname": P0.alert_name,
          "pod": ",".join(P0.problem_hosts), "event_hosts": ",".join(P0.event_hosts),
          "change_id": P0.change_ids[0], "api": P0.api}


def snapshot(**kw):
    args = dict(event_id=7, incident_id=42, title=P0.title, labels=LABELS, annotations={"error_rate": "42.6%"},
                severity="P0", alert_type="PROBLEM", starts_at=datetime(2026, 1, 15, 2, 3, 12), default_tenant="t0")
    args.update(kw)
    return snapshot_from_event(**args)


def test_snapshot_maps_labels_into_the_frozen_alert_contract():
    s = snapshot()
    assert s.alert_id == "alt-inc42" and s.tenant_id == P0.tenant_id and s.service_id == P0.service_id
    assert s.problem_hosts == P0.problem_hosts and s.event_hosts == P0.event_hosts and s.change_ids == P0.change_ids
    assert s.occurred_at.tzinfo is not None and s.impact == {"error_rate": "42.6%"}


def test_snapshot_defaults_when_labels_are_missing():
    s = snapshot(labels={}, annotations={}, incident_id=None, starts_at=None)
    assert s.alert_id == "alt-evt7" and s.tenant_id == "t0" and s.service_id == "unknown-service"
    assert s.problem_hosts == () and s.change_ids == ()


def service(runtime_factory, store=None):
    clock = lambda: datetime.now(timezone.utc)
    return build_service(store=store or MemoryRunStore(), queue=MemoryTaskQueue(clock), runtime_factory=runtime_factory,
                         loop_factory=RuleFollowingAgents(FIXTURE), workers=2, poll_seconds=0.01)


def test_webhook_alert_runs_to_a_concluded_incident_with_a_report():
    svc = service(lambda: ReplayRuntime(FIXTURE))
    incident_id = svc.submit(snapshot())
    svc.run_until_settled(incident_id)
    view = svc.describe(incident_id)
    assert view["status"] == "CONCLUDED" and view["report"]["artifact_type"] == "root_cause_report"
    assert [d["kind"] for d in view["decisions"]] == ["PLAN", "CONCLUDE"]
    assert incident_id not in svc.active()


def test_same_upstream_incident_maps_to_one_orchestration_incident():
    svc = service(lambda: ReplayRuntime(FIXTURE))
    first, second = svc.submit(snapshot(event_id=1)), svc.submit(snapshot(event_id=2))
    assert first == second == "inc-alt-inc42"
    from app.contracts.task import TaskKind
    assert sum(t.kind is TaskKind.PLANNING for t in svc.store.tasks_for_incident(first)) == 1


def test_background_threads_drive_the_incident_and_stop_cleanly():
    svc = service(lambda: ReplayRuntime(FIXTURE))
    svc.start()
    try:
        incident_id = svc.submit(snapshot())
        deadline = time.monotonic() + 20
        while incident_id in svc.active() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert svc.describe(incident_id)["status"] == "CONCLUDED"
    finally:
        svc.stop()
    assert all(not t.is_alive() for t in svc._threads)


def test_restart_resumes_unfinished_incidents():
    store = MemoryRunStore()
    first = service(lambda: ReplayRuntime(FIXTURE), store=store)
    incident_id = first.submit(snapshot())          # 只开了 Incident，进程就“重启”了
    second = service(lambda: ReplayRuntime(FIXTURE), store=store)
    assert second.resume_unfinished() == 1 and second.active() == [incident_id]


def test_unconnected_runtime_never_fabricates_evidence():
    obs = UnconnectedRuntime().execute("metrics.query_range", {"service": "x"})
    assert obs.status is ObservationStatus.ERROR and obs.error_code == "TOOL_NOT_CONNECTED" and obs.evidence == ()


# ---------------------------------------------------------------- 路由层：接入失败不影响告警接收

def _result(status="FIRING"):  # 与旧接入层归一化后的取值一致
    alert = SimpleNamespace(id=7, status=status, title=P0.title, labels_json=json.dumps(LABELS),
                            annotations_json="{}", severity="P0", alert_type="PROBLEM", starts_at=None)
    return SimpleNamespace(alert=alert, incident=SimpleNamespace(id=42))


def _http(service):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(orchestration=service)))


def test_route_submits_firing_alerts_only():
    from app.api.routes import _submit_orchestration
    svc = service(lambda: ReplayRuntime(FIXTURE))
    assert _submit_orchestration(_http(svc), _result()) == "inc-alt-inc42"
    assert _submit_orchestration(_http(svc), _result(status="RESOLVED")) is None
    assert _submit_orchestration(_http(None), _result()) is None   # 未开启


def test_route_swallows_orchestration_failures():
    from app.api.routes import _submit_orchestration

    class Broken:
        def submit(self, snapshot):
            raise ConnectionError("redis down")

    assert _submit_orchestration(_http(Broken()), _result()) is None


@pytest.mark.parametrize("bad", [{"severity": "P9"}, {"alert_type": "UNKNOWN"}])
def test_invalid_alert_fields_are_rejected_before_opening_an_incident(bad):
    with pytest.raises(ValueError):
        snapshot(**bad)
