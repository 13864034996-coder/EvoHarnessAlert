"""Agent Loop 接口：读取只读上下文，产出下一步决策。

一次 Decision 对应一次模型调用，可以包含多个并行工具调用（function calling），
所以 P0 Problem Skill 才能做到“3 次模型调用、12 次工具调用”的预算组合。
终止类动作（publish / need_more_evidence / escalate）必须单独出现。

本阶段提供 ScriptedLoop：按脚本返回决策，用来在不接模型的情况下测试 Harness。
接入 DeepSeek 时只需实现同一个 AgentLoop 协议。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol, Union

from pydantic import Field, model_validator

from app.contracts.action import ActionProposal, ActionType
from app.contracts.artifact import ArtifactV1
from app.contracts.common import ContractModel
from app.contracts.evidence import EvidenceRecord
from app.contracts.observation import Observation
from app.contracts.replay import AlertSnapshot
from app.contracts.task import Task

TERMINAL_ACTIONS = frozenset({
    ActionType.PUBLISH_ARTIFACT, ActionType.PUBLISH_DECISION,
    ActionType.NEED_MORE_EVIDENCE, ActionType.ESCALATE_TO_HUMAN,
})


class ModelCall(ContractModel):
    """一次 HTTP 级模型调用的明细。

    一个 Decision 可能对应多次调用（JSON 格式不合法时 Loop 内部会修复一次）。
    只记录总和会把“两次各 4K”误读成“一次 8K”，所以每次调用单独留痕。
    """

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    finish_reason: str | None = None
    format_repair: bool = False          # 这次调用是不是为了修复上一次的格式错误
    format_error: str | None = None      # 这次输出没通过格式校验的原因；通过时为 None
    content_excerpt: str | None = None   # 只在格式错误时保留，截断，用于事后分析
    auto_fixed: bool = False             # 格式错误已由确定性的尾部括号修正解决，没有再调用模型


class Decision(ContractModel):
    actions: tuple[ActionProposal, ...] = Field(min_length=1)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    calls: tuple[ModelCall, ...] = ()    # ScriptedLoop 不填；LLMAgentLoop 每次调用一条

    @model_validator(mode="after")
    def _terminal_alone(self) -> "Decision":
        if any(a.type in TERMINAL_ACTIONS for a in self.actions) and len(self.actions) > 1:
            raise ValueError("终止类动作必须单独出现在一次决策中")
        return self

    @property
    def terminal(self) -> ActionProposal | None:
        first = self.actions[0]
        return first if first.type in TERMINAL_ACTIONS else None


@dataclass(frozen=True)
class RemainingBudget:
    model_calls: int
    tool_calls: int
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class LoopContext:
    """Harness 为本次决策构造的只读上下文。只含证据摘要，不含原始数据。"""

    task: Task
    alert: AlertSnapshot
    step: int
    observations: tuple[Observation, ...]
    evidence: tuple[EvidenceRecord, ...]
    remaining: RemainingBudget
    # 上游任务已发布的 Artifact（汇总任务据此做决策）；只读。
    input_artifacts: tuple[ArtifactV1, ...] = ()
    # 本 Incident 已落库的决策记录（Coordinator 决策 / 处置计划 / Safety 审查）；
    # 只提供给 Coordinator、Remediation、Safety 这类决策角色，例如 Safety 据此审查处置计划。
    incident_records: tuple = ()
    # 上一次提交被 Harness 拒绝的原因；repair_mode 下只允许重新提交，不允许再调工具。
    feedback: str | None = None
    repair_mode: bool = False


class AgentLoop(Protocol):
    def decide(self, ctx: LoopContext) -> Decision: ...


ScriptStep = Union[Decision, Callable[[LoopContext], Decision]]


class ScriptExhausted(RuntimeError):
    pass


class ScriptedLoop:
    """按顺序返回预设决策；步骤可以是 Decision，也可以是根据上下文生成 Decision 的函数。"""

    def __init__(self, steps: list[ScriptStep]):
        self._steps = list(steps)
        self.contexts: list[LoopContext] = []  # 记录收到的上下文，便于测试断言

    def decide(self, ctx: LoopContext) -> Decision:
        self.contexts.append(ctx)
        if not self._steps:
            raise ScriptExhausted("脚本决策已用完")
        step = self._steps.pop(0)
        return step(ctx) if callable(step) else step
