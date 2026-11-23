"""处置闭环中的确定性部分：执行器、恢复验证器和若干共享工具函数。

执行器和验证器不调用模型——“执行哪个动作、按什么阈值判定恢复”都已经写在
通过审查和审批的计划里。它们仍然实现 AgentLoop 接口，好让 Harness 统一负责
预算、轨迹、Checkpoint 和写操作授权。

两个 Loop 都从 ctx.observations 推导进度而不是保存内部状态：Worker 崩溃后由新 Worker
接手时，Harness 会从 Checkpoint 恢复观察结果，Loop 自然从下一个动作继续，不会重做。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from app.contracts.action import ActionProposal, ActionType
from app.contracts.common import RiskLevel
from app.contracts.observation import Observation, ObservationStatus
from app.contracts.remediation import PlannedAction, VerificationCheck
from app.orchestration.loop import Decision, LoopContext
from app.orchestration.tools import TOOL_REGISTRY

# 执行器在计划参数之外注入的字段；授权时要先去掉再与计划比对。
INJECTED_ARGS = ("idempotency_key", "incident_id")


def idempotency_key(incident_id: str, action_id: str) -> str:
    return f"{incident_id}:{action_id}"


def args_fingerprint(args: dict[str, Any]) -> str:
    canonical = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def strip_injected(args: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in args.items() if k not in INJECTED_ARGS}


def _is_write(observation: Observation) -> bool:
    spec = TOOL_REGISTRY.get(observation.tool)
    return spec is not None and spec.risk_level is not RiskLevel.R0


# ---------------------------------------------------------------- 执行器

class ExecutionLoop:
    """按顺序执行已授权的动作；任何一个失败（包括被拒绝授权）就停止并如实报告。"""

    def __init__(self, incident_id: str, actions: list[PlannedAction]):
        self.incident_id = incident_id
        self.actions = list(actions)

    def decide(self, ctx: LoopContext) -> Decision:
        results = [o for o in ctx.observations if _is_write(o)]
        failed = next((o for o in results if o.status is not ObservationStatus.SUCCESS), None)
        if failed is not None or len(results) >= len(self.actions):
            return self._report(results)

        action = self.actions[len(results)]
        key = idempotency_key(self.incident_id, action.action_id)
        return Decision(actions=[ActionProposal(
            type=ActionType.TOOL_CALL,
            reason=f"执行已授权动作 {action.action_id}",
            tool=action.tool,
            args={**action.args, "idempotency_key": key, "incident_id": self.incident_id},
            risk_level=action.risk_level,
            idempotency_key=key,
        )])

    def _report(self, results: list[Observation]) -> Decision:
        facts, refs, gaps = [], [], []
        for action, obs in zip(self.actions, results):
            if obs.status is ObservationStatus.SUCCESS and obs.evidence:
                ids = [e.evidence_id for e in obs.evidence]
                facts.append({"statement": f"{action.action_id} {action.tool} 执行成功：{obs.summary}"[:500],
                              "evidence_ids": ids})
                refs.extend({"evidence_id": e.evidence_id, "kind": e.kind.value} for e in obs.evidence)
            else:
                gaps.append(f"{action.action_id} {action.tool} 执行失败（{obs.error_code or '无执行记录'}）：{obs.summary}"[:500])
        for action in self.actions[len(results):]:
            gaps.append(f"{action.action_id} 未执行：前序动作失败")
        draft = {
            "artifact_type": "execution_report",
            "facts": facts,
            "evidence_refs": refs,
            "confidence": 1.0 if not gaps else 0.0,
            "gaps": gaps,
        }
        return Decision(actions=[ActionProposal(type=ActionType.PUBLISH_ARTIFACT, reason="执行结束",
                                                artifact_draft=draft)])


# ---------------------------------------------------------------- 恢复验证

@dataclass(frozen=True)
class CheckOutcome:
    check: VerificationCheck
    passed: bool
    value: float | None
    evidence_id: str | None
    reason: str


def _outcome(check: VerificationCheck, obs: Observation | None) -> CheckOutcome:
    if obs is None:
        return CheckOutcome(check, False, None, None, "未执行")
    if obs.status is not ObservationStatus.SUCCESS or not obs.evidence:
        return CheckOutcome(check, False, None, None, f"取数失败（{obs.error_code}）")
    evidence = obs.evidence[0]
    raw = evidence.attributes.get(check.attribute)
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return CheckOutcome(check, False, None, evidence.evidence_id, f"证据缺少数值字段 {check.attribute}")
    value = float(raw)
    return CheckOutcome(check, check.passes(value), value, evidence.evidence_id,
                        f"{check.attribute}={value:g}，要求 {check.comparator} {check.threshold:g}")


def check_passes(check: VerificationCheck, obs: Observation | None) -> tuple[bool, str]:
    """单项检查的唯一判定口径：验证器写报告和编排层判定恢复都用它。"""
    outcome = _outcome(check, obs)
    return outcome.passed, outcome.reason


def evaluate_checks(checks: list[VerificationCheck], observations: list[Observation]) -> list[CheckOutcome]:
    """验证器内部使用：第 n 个只读观察结果对应它发出的第 n 个检查。"""
    reads = [o for o in observations if not _is_write(o)]
    return [_outcome(check, reads[i] if i < len(reads) else None) for i, check in enumerate(checks)]


class VerificationLoop:
    """逐个执行计划里的验证取数，再发布验证报告；是否恢复由编排层按同一函数判定。"""

    def __init__(self, checks: list[VerificationCheck]):
        self.checks = list(checks)

    def decide(self, ctx: LoopContext) -> Decision:
        reads = [o for o in ctx.observations if not _is_write(o)]
        if len(reads) < len(self.checks):
            check = self.checks[len(reads)]
            return Decision(actions=[ActionProposal(type=ActionType.TOOL_CALL, reason=f"恢复验证：{check.description}",
                                                    tool=check.tool, args=dict(check.args))])

        outcomes = evaluate_checks(self.checks, list(ctx.observations))
        facts, refs, gaps = [], [], []
        known = {e.evidence_id: e for e in ctx.evidence}
        for o in outcomes:
            if o.evidence_id and o.evidence_id in known:
                verdict = "通过" if o.passed else "未通过"
                facts.append({"statement": f"{o.check.description}：{o.reason}，{verdict}"[:500],
                              "evidence_ids": [o.evidence_id]})
                refs.append({"evidence_id": o.evidence_id, "kind": known[o.evidence_id].kind.value})
            if not o.passed:
                gaps.append(f"{o.check.description} 未通过：{o.reason}"[:500])
        draft = {
            "artifact_type": "verification_report",
            "facts": facts,
            "evidence_refs": list({r["evidence_id"]: r for r in refs}.values()),
            "confidence": 1.0 if not gaps else 0.0,
            "gaps": gaps,
        }
        return Decision(actions=[ActionProposal(type=ActionType.PUBLISH_ARTIFACT, reason="验证结束",
                                                artifact_draft=draft)])
