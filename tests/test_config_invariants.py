"""编排配置的自洽性：任何预算 / 上限的修改都必须仍满足这里的不变式。

1.4.0 之前，P1 的首轮上限（3）小于路由规则要求的必选 Skill 数（4），P2/P3 的 Incident 预算
放不下必选 Skill 的预留额度——Coordinator 的合规计划必然被拒，只能靠兜底计划蒙混过去。
现有样例只有 P0，所以一直没被发现。这些测试把“配置必须自洽”变成 CI 检查。
"""
from itertools import product

import pytest

from app.contracts import AlertType, Severity
from app.contracts.replay import AlertSnapshot
from app.orchestration import route
from app.orchestration.tools import CAPABILITY_PROFILES, COORDINATOR, COORDINATOR_SYNTHESIS_BUDGET, SKILL_PROFILES
from app.orchestration.workflow import INCIDENT_BUDGET, MAX_PARALLEL


def _alert(alert_type, priority, change, hosts):
    return AlertSnapshot(
        alert_id="a", occurred_at="2026-01-01T00:00:00+08:00", tenant_id="t", environment="production",
        priority=priority, alert_type=alert_type, alert_name="n", title="t", service_id="s", api="GET /",
        problem_hosts=("h",) if hosts else (), event_hosts=(), change_ids=("c",) if change else ())


COMBOS = list(product(AlertType, Severity, (True, False), (True, False)))


@pytest.mark.parametrize("alert_type,priority,change,hosts", COMBOS)
def test_first_round_limit_fits_every_routed_plan(alert_type, priority, change, hosts):
    required = route(_alert(alert_type, priority, change, hosts)).required
    assert len(required) <= MAX_PARALLEL[priority][0], (
        f"{priority.value} {alert_type.value} 需要 {len(required)} 个必选 Skill，首轮上限只有 {MAX_PARALLEL[priority][0]}")


@pytest.mark.parametrize("priority", list(Severity))
def test_worst_case_first_round_fits_incident_budget(priority):
    """首轮派满上限个最贵任务（必选 Skill 与专家 Agent 都可能被选中），加上规划和汇总预留，全部按上限计。"""
    limit = MAX_PARALLEL[priority][0]
    budgets = [p.budget for p in (*SKILL_PROFILES.values(), *CAPABILITY_PROFILES.values())]
    worst_in = sum(sorted((b.input_tokens for b in budgets), reverse=True)[:limit])
    worst_out = sum(sorted((b.output_tokens for b in budgets), reverse=True)[:limit])
    need_in = COORDINATOR.budget.input_tokens + worst_in + COORDINATOR_SYNTHESIS_BUDGET.input_tokens
    need_out = COORDINATOR.budget.output_tokens + worst_out + COORDINATOR_SYNTHESIS_BUDGET.output_tokens
    cap_in, cap_out = INCIDENT_BUDGET[priority]
    assert need_in <= cap_in and need_out <= cap_out, (
        f"{priority.value} 首轮最坏需要 {need_in}/{need_out}，Incident 预算只有 {cap_in}/{cap_out}")


@pytest.mark.parametrize("priority", list(Severity))
def test_every_routed_plan_passes_the_planning_budget_check(priority):
    """与上一条互补：直接用编排层的规划校验跑一遍每种路由组合，确认不会因为预算被拒。"""
    from app.orchestration import IncidentOrchestrator, MemoryRunStore, MemoryTaskQueue
    from app.orchestration.workflow import default_plan
    from test_orchestration import FakeClock

    for alert_type, change, hosts in product(AlertType, (True, False), (True, False)):
        alert = _alert(alert_type, priority, change, hosts)
        clock, store = FakeClock(), MemoryRunStore()
        orch = IncidentOrchestrator(store, MemoryTaskQueue(clock), clock=clock)
        incident_id = orch.open_incident(alert)
        incident = store.get_incident(incident_id)
        orch._check_plan(incident, default_plan(alert), first_round=True)
