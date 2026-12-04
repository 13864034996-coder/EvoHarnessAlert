from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from app.agents.events import AgentTask, AgentTurnResult, CollaborationBlackboard


class AgentCapability(str, Enum):
    UNDERSTANDING = "UNDERSTANDING"  # 理解/解析输入（规则实现）
    SAFETY = "SAFETY"
    CONTEXT = "CONTEXT"              # 准备上下文（记忆/RAG/Runbook）
    RESPONSE = "RESPONSE"
    COORDINATION = "COORDINATION"


@dataclass(frozen=True)
class AgentProfile:
    name: str
    capabilities: frozenset[AgentCapability] = field(default_factory=frozenset)
    system_prompt: str = ""
    memory_policy: str = "none"
    model_profile: str = "default"
    tool_permissions: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class AgentDecision:
    claim: bool
    confidence: float = 0.0  # 认领置信度（0~1）
    reason: str = ""


class AutonomousAgent(Protocol):
    # decide：表态是否认领（只读黑板，不改状态）
    def decide(self, task: AgentTask, board: CollaborationBlackboard) -> AgentDecision:
        ...

    # act：真正执行任务并返回结果（发布产物/消息/新任务）
    def act(self, task: AgentTask, board: CollaborationBlackboard) -> AgentTurnResult:
        ...


@dataclass(frozen=True)
class AgentCandidate:
    agent: AutonomousAgent
    decision: AgentDecision # 对应决策


class AgentRegistry:
    # Agent 注册中心：持有全部 Agent，按任务返回候选名单
    def __init__(self, agents: list[AutonomousAgent]):
        self._agents = list(agents)  # 保存 Agent 列表

    @property
    def agents(self) -> list[AutonomousAgent]:
        return list(self._agents)  # 返回只读副本

    def candidates_for(self, task: AgentTask, board: CollaborationBlackboard) -> list[AutonomousAgent]:
        return [candidate.agent for candidate in self.candidate_decisions_for(task, board)]

    def candidate_decisions_for(self, task: AgentTask, board: CollaborationBlackboard) -> list[AgentCandidate]:
        candidates = []
        for agent in self._agents:
            if not self._has_required_capability(agent, task):
                continue
            decision = agent.decide(task, board)
            if decision.claim:  # 认领才加入候选
                candidates.append(AgentCandidate(agent, decision))
        return sorted(candidates, key=lambda item: item.decision.confidence, reverse=True)

    def _has_required_capability(self, agent: AutonomousAgent, task: AgentTask) -> bool:
        if not task.required_capabilities:  # 无能力要求则任意 Agent 可做
            return True
        agent_capabilities = {capability.value for capability in agent.profile.capabilities}
        return set(task.required_capabilities).issubset(agent_capabilities)  # 任务能力须是 Agent 子集