"""ArtifactV1：Agent 之间唯一的交接对象。

规则（对应文档 0 章 artifact、8.6 受控 Handoff、10.3.1 Validate）：
1. 每条事实必须引用至少一个 evidence_id，且该 id 必须出现在 evidence_refs；
2. 每个 Artifact 最多 3 个可证伪的根因假设；
3. 假设只有拿到至少两类独立的实时证据才能标为 CONFIRMED，知识库不计入；
4. Artifact 不可变，修改只能发布新 version。
"""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import Field, model_validator

from app.contracts.common import Capability, ContractModel, EvidenceKind
from app.contracts.evidence import EVIDENCE_ID_PATTERN, EvidenceRef

SKILL_VERSION_PATTERN = r"^[a-z][a-z0-9\-]*@\d+\.\d+\.\d+$"
MAX_HYPOTHESES = 3
MIN_INDEPENDENT_KINDS_FOR_CONFIRMED = 2
# 不能用来确认根因的证据类型。
NON_CONFIRMING_KINDS = frozenset({EvidenceKind.KNOWLEDGE, EvidenceKind.ACTION})


class HypothesisStatus(str, Enum):
    HYPOTHESIS = "HYPOTHESIS"  # 待验证
    LIKELY = "LIKELY"          # 有支持证据但尚未满足确认门槛
    CONFIRMED = "CONFIRMED"    # 至少两类独立实时证据
    RULED_OUT = "RULED_OUT"    # 已被反证排除


class Fact(ContractModel):
    statement: str = Field(min_length=1, max_length=500)
    evidence_ids: tuple[str, ...] = Field(min_length=1)


class Hypothesis(ContractModel):
    id: str = Field(pattern=r"^hyp_[a-z0-9_]+$")
    statement: str = Field(min_length=1, max_length=500)
    status: HypothesisStatus = HypothesisStatus.HYPOTHESIS
    confidence: float = Field(ge=0.0, le=1.0)
    supporting_evidence: tuple[str, ...] = ()
    # 反证可以是 evidence_id，也可以是尚未取证的文字说明。
    counter_evidence: tuple[str, ...] = ()
    next_verification: str | None = Field(default=None, max_length=300)


class NextTaskProposal(ContractModel):
    """Agent 只能提议下一步任务；是否创建由 Coordinator 建议、Harness 决定。"""

    capability: Capability
    goal: str = Field(min_length=1, max_length=300)
    evidence_ids: tuple[str, ...] = ()


class ArtifactV1(ContractModel):
    schema_version: Literal["ArtifactV1"] = "ArtifactV1"
    artifact_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    incident_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    artifact_type: str = Field(min_length=1, description="例如 log_evidence_pack / root_cause_report")
    producer_agent: str = Field(min_length=1)
    producer_skill_version: str = Field(pattern=SKILL_VERSION_PATTERN)
    context_version: str = Field(min_length=1)

    facts: tuple[Fact, ...] = ()
    hypotheses: tuple[Hypothesis, ...] = Field(default=(), max_length=MAX_HYPOTHESES)
    evidence_refs: tuple[EvidenceRef, ...] = ()
    confidence: float = Field(ge=0.0, le=1.0)
    gaps: tuple[str, ...] = ()
    next_task_proposals: tuple[NextTaskProposal, ...] = ()

    @property
    def publish_key(self) -> str:
        """发布幂等键：同键重试返回原 Artifact，不产生重复 handoff。"""
        return f"{self.incident_id}:{self.task_id}:{self.artifact_type}:v{self.version}"

    def evidence_kinds(self, evidence_ids: tuple[str, ...]) -> set[EvidenceKind]:
        index = {ref.evidence_id: ref.kind for ref in self.evidence_refs}
        return {index[eid] for eid in evidence_ids if eid in index}

    @model_validator(mode="after")
    def _check_evidence_chain(self) -> "ArtifactV1":
        ref_ids = [ref.evidence_id for ref in self.evidence_refs]
        if len(ref_ids) != len(set(ref_ids)):
            raise ValueError("evidence_refs 中存在重复 evidence_id")
        known = set(ref_ids)

        for fact in self.facts:
            missing = [eid for eid in fact.evidence_ids if eid not in known]
            if missing:
                raise ValueError(f"事实引用了未登记的证据 {missing}: {fact.statement}")

        hyp_ids = [hyp.id for hyp in self.hypotheses]
        if len(hyp_ids) != len(set(hyp_ids)):
            raise ValueError("hypotheses 中存在重复 id")

        for hyp in self.hypotheses:
            missing = [eid for eid in hyp.supporting_evidence if eid not in known]
            if missing:
                raise ValueError(f"假设 {hyp.id} 引用了未登记的证据 {missing}")
            if hyp.status is HypothesisStatus.CONFIRMED:
                kinds = self.evidence_kinds(hyp.supporting_evidence) - NON_CONFIRMING_KINDS
                if len(kinds) < MIN_INDEPENDENT_KINDS_FOR_CONFIRMED:
                    raise ValueError(
                        f"假设 {hyp.id} 标为 CONFIRMED，但独立实时证据类型只有 "
                        f"{sorted(k.value for k in kinds)}，至少需要 {MIN_INDEPENDENT_KINDS_FOR_CONFIRMED} 类"
                    )

        for proposal in self.next_task_proposals:
            missing = [eid for eid in proposal.evidence_ids if eid not in known]
            if missing:
                raise ValueError(f"任务提议引用了未登记的证据 {missing}")

        # 什么都没查到时，必须明确说明缺口，不能发布空 Artifact。
        if not self.facts and not self.hypotheses and not self.gaps:
            raise ValueError("Artifact 没有事实和假设时必须填写 gaps")
        return self


__all__ = [
    "ArtifactV1",
    "EVIDENCE_ID_PATTERN",
    "Fact",
    "Hypothesis",
    "HypothesisStatus",
    "NextTaskProposal",
]
