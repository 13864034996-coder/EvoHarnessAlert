"""RBAC + ABAC：角色权限、租户 / 环境 / 服务属性、通配符只对管理员生效、检索范围、接口层判定。"""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.access import Action, Resource, Subject, authorize, knowledge_scope, knowledge_tenants, subject_from_user

R = Resource("tenant-a", "production", "order-service")


def subj(*roles, tenants=("tenant-a",), envs=("production",), services=()):
    return Subject("u", frozenset(roles), frozenset(tenants), frozenset(envs), frozenset(services))


@pytest.mark.parametrize("subject,action,allowed", [
    (subj("ROLE_VIEWER"), Action.VIEW_INCIDENT, True),
    (subj("ROLE_VIEWER"), Action.APPROVE_ACTION, False),                         # RBAC
    (subj("ROLE_ADMIN", tenants=("*",), envs=("*",)), Action.APPROVE_ACTION, False),  # 职责分离：管理员不审批
    (subj("ROLE_KNOWLEDGE_EDITOR"), Action.VIEW_INCIDENT, False),
    (subj("ROLE_ONCALL_LEAD", tenants=("tenant-b",)), Action.APPROVE_ACTION, False),  # 租户
    (subj("ROLE_ONCALL_LEAD", envs=("staging",)), Action.APPROVE_ACTION, False),     # 环境
    (subj("ROLE_ONCALL_LEAD", tenants=("*",), envs=("*",)), Action.VIEW_INCIDENT, False),  # 非管理员的 * 不算
    (subj("ROLE_ADMIN", tenants=("*",), envs=("*",)), Action.VIEW_INCIDENT, True),
    (subj("ROLE_SERVICE_OWNER", services=("pay-service",)), Action.APPROVE_ACTION, False),  # 服务 Owner 限本服务
    (subj("ROLE_SERVICE_OWNER", services=("order-service",)), Action.APPROVE_ACTION, True),
    (subj("ROLE_ONCALL_ENGINEER"), Action.APPROVE_ACTION, True),                  # 未限定服务：不按服务限制
    (subj("ROLE_VIEWER", tenants=(), envs=()), Action.VIEW_INCIDENT, False),      # 没有属性 = 没有授权
])
def test_authorize(subject, action, allowed):
    assert authorize(subject, action, R).allowed is allowed


def test_approval_roles_map_to_orchestration_names():
    assert subj("ROLE_ONCALL_LEAD", "ROLE_ADMIN").approval_roles == frozenset({"oncall_lead"})


def test_knowledge_scope_per_subject():
    assert knowledge_tenants(subj("ROLE_ADMIN", tenants=("*",))) is None
    assert knowledge_tenants(subj("ROLE_VIEWER", tenants=("tenant-a", "*"))) == ("tenant-a",)
    assert knowledge_tenants(subj("ROLE_VIEWER", tenants=())) == ()


def test_local_retrieval_never_returns_other_tenants_chunks():
    from app.core.config import Settings
    from app.models.entities import Base
    from app.services.knowledge import KnowledgeService
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    svc = KnowledgeService(db, Settings(knowledge_backend="local", knowledge_vector_enabled=False))
    svc.ingest("A 手册", "库存预占超时排查：对比新旧版本", "tenant-a")
    svc.ingest("B 手册", "库存预占超时排查：检查依赖健康", "tenant-b")
    svc.ingest("通用手册", "库存预占超时的通用处理", "*")
    sources = lambda r: {x.source for x in r}
    assert sources(svc.retrieve("库存预占超时", 5, tenant_ids=("tenant-a",))) == {"A 手册", "通用手册"}
    token = knowledge_scope.set(())
    try:
        assert sources(svc.retrieve("库存预占超时", 5)) == {"通用手册"}   # 没有租户授权只能看全局文档
    finally:
        knowledge_scope.reset(token)
    assert sources(svc.retrieve("库存预占超时", 5)) == {"A 手册", "B 手册", "通用手册"}  # 未设范围（后台任务）不过滤


# ---------------------------------------------------------------- 接口层

def _user(name, roles, **attrs):
    return SimpleNamespace(username=name, roles=list(roles), attributes_json=json.dumps(attrs))


def _http_with_incident():
    from datetime import datetime, timezone
    from app.orchestration import MemoryRunStore, MemoryTaskQueue, ReplayRuntime
    from app.orchestration.service import build_service
    from test_fixture_suite import RuleFollowingAgents
    from test_orchestration import FIXTURE
    from test_orchestration_service import snapshot
    svc = build_service(store=MemoryRunStore(), queue=MemoryTaskQueue(lambda: datetime.now(timezone.utc)),
                        runtime_factory=lambda: ReplayRuntime(FIXTURE), loop_factory=RuleFollowingAgents(FIXTURE))
    iid = svc.submit(snapshot())   # tenant-groupbuy / production / groupbuy-order-service
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(orchestration=svc))), iid


def test_incident_view_is_hidden_from_other_tenants_as_404():
    from app.api.routes import orchestration_incident
    http, iid = _http_with_incident()
    ok = _user("a", ["ROLE_VIEWER"], tenants=["tenant-groupbuy"], environments=["production"])
    assert orchestration_incident(iid, http, ok)["incidentId"] == iid
    other = _user("b", ["ROLE_VIEWER"], tenants=["tenant-other"], environments=["production"])
    with pytest.raises(HTTPException) as info:
        orchestration_incident(iid, http, other)
    assert info.value.status_code == 404


def test_approval_endpoint_checks_access_then_orchestration_rules():
    from app.api.routes import orchestration_approve
    http, iid = _http_with_incident()
    viewer = _user("v", ["ROLE_VIEWER"], tenants=["tenant-groupbuy"], environments=["production"])
    with pytest.raises(HTTPException) as info:
        orchestration_approve(iid, "act_x", {"approve": True}, http, viewer)
    assert info.value.status_code == 404                     # RBAC：观察员没有审批权
    lead = _user("l", ["ROLE_ONCALL_LEAD"], tenants=["tenant-groupbuy"], environments=["production"])
    with pytest.raises(HTTPException) as info:
        orchestration_approve(iid, "act_x", {"approve": True}, http, lead)
    assert info.value.status_code == 403 and "等待审批" in info.value.detail   # 过了 ABAC，编排层按状态拒绝
