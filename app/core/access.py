"""RBAC + ABAC 访问控制（文档 17 章）。

判定 = 角色允许该动作（RBAC） 且 主体属性覆盖资源属性（ABAC：租户、环境、服务），默认拒绝。

- 通配符 "*" 只对平台管理员生效；其他角色必须显式授予租户 / 环境 / 服务，避免“配错一个 * 就看到所有租户”；
- 平台管理员管理平台，不审批处置动作（职责分离）；处置审批的风险等级规则仍由编排层 APPROVER_ROLES 唯一定义；
- 知识检索按主体的租户先过滤再召回（ES 两路都带过滤条件），通过 ContextVar 传到检索层，不改各调用链签名。
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum

ADMIN = "ROLE_ADMIN"


class Action(str, Enum):
    VIEW_INCIDENT = "view_incident"
    SEARCH_KNOWLEDGE = "search_knowledge"
    MANAGE_KNOWLEDGE = "manage_knowledge"
    APPROVE_ACTION = "approve_action"
    APPROVE_SKILL = "approve_skill"


ROLE_PERMISSIONS: dict[str, frozenset[Action]] = {
    ADMIN: frozenset({Action.VIEW_INCIDENT, Action.SEARCH_KNOWLEDGE, Action.MANAGE_KNOWLEDGE}),
    "ROLE_VIEWER": frozenset({Action.VIEW_INCIDENT, Action.SEARCH_KNOWLEDGE}),
    "ROLE_ONCALL_ENGINEER": frozenset({Action.VIEW_INCIDENT, Action.SEARCH_KNOWLEDGE, Action.APPROVE_ACTION}),
    "ROLE_ONCALL_LEAD": frozenset({Action.VIEW_INCIDENT, Action.SEARCH_KNOWLEDGE, Action.APPROVE_ACTION,
                                   Action.APPROVE_SKILL}),
    "ROLE_SERVICE_OWNER": frozenset({Action.VIEW_INCIDENT, Action.SEARCH_KNOWLEDGE, Action.APPROVE_ACTION}),
    "ROLE_KNOWLEDGE_EDITOR": frozenset({Action.SEARCH_KNOWLEDGE, Action.MANAGE_KNOWLEDGE}),
    "ROLE_SKILL_OWNER": frozenset({Action.VIEW_INCIDENT, Action.APPROVE_SKILL}),
}


@dataclass(frozen=True)
class Subject:
    user_id: str
    roles: frozenset[str]
    tenants: frozenset[str] = frozenset()
    environments: frozenset[str] = frozenset()
    services: frozenset[str] = frozenset()

    @property
    def is_admin(self) -> bool:
        return ADMIN in self.roles

    def scope(self, values: frozenset[str]) -> frozenset[str] | None:
        """None 表示不限（仅管理员的 "*"）；否则返回显式授予的集合。"""
        return None if self.is_admin and "*" in values else values - {"*"}

    @property
    def approval_roles(self) -> frozenset[str]:
        """映射为编排层审批角色名：ROLE_ONCALL_LEAD -> oncall_lead。"""
        return frozenset(r.removeprefix("ROLE_").lower() for r in self.roles if r != ADMIN)


@dataclass(frozen=True)
class Resource:
    tenant_id: str
    environment: str | None = None
    service_id: str | None = None


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    reason: str


def authorize(subject: Subject, action: Action, resource: Resource) -> AccessDecision:
    if not any(action in ROLE_PERMISSIONS.get(r, frozenset()) for r in subject.roles):
        return AccessDecision(False, f"角色 {sorted(subject.roles)} 不允许 {action.value}")
    # 租户、环境必须显式授权；服务只在授予了具体服务列表时才限制（主要用于服务 Owner）。
    for attr, value, granted, required in (("租户", resource.tenant_id, subject.tenants, True),
                                           ("环境", resource.environment, subject.environments, True),
                                           ("服务", resource.service_id, subject.services, False)):
        if value is None or value == "*" or (not required and not granted - {"*"}):
            continue
        scope = subject.scope(granted)
        if scope is not None and value not in scope:
            return AccessDecision(False, f"{attr} {value} 不在授权范围内")
    return AccessDecision(True, "ok")


def subject_from_user(user) -> Subject:
    attrs = json.loads(getattr(user, "attributes_json", None) or "{}")
    return Subject(user_id=user.username, roles=frozenset(user.roles),
                   tenants=frozenset(attrs.get("tenants", [])), environments=frozenset(attrs.get("environments", [])),
                   services=frozenset(attrs.get("services", [])))


# ---------------------------------------------------------------- 检索范围（ContextVar）

knowledge_scope: ContextVar[tuple[str, ...] | None] = ContextVar("knowledge_scope", default=None)


def knowledge_tenants(subject: Subject) -> tuple[str, ...] | None:
    """检索时可见的租户：None = 不限（仅管理员）；空元组 = 只能看全局共享文档。"""
    scope = subject.scope(subject.tenants)
    return None if scope is None else tuple(sorted(scope))
