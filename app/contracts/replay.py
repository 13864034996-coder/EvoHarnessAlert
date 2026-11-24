"""冻结回放样例（Golden Sample）的 Schema 与加载器。

一个样例 = 固定告警输入 + 冻结的工具返回 + 期望结果 + 参考答案 Artifact。
评测 Harness 用它替换真实工具，回放整条链路；评测环境不允许任何写工具。

工具匹配规则：样例里的 request.args 是“必须匹配的参数子集”，实际调用多出的
参数（如 limit）不参与匹配；多条同时命中时取约束最多的一条，仍并列则报错，
避免回放结果依赖样例书写顺序。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, model_validator

from app.contracts.artifact import ArtifactV1, HypothesisStatus
from app.contracts.common import AlertType, Capability, ContractModel, RiskLevel, Severity
from app.contracts.decision import SkillName
from app.contracts.evidence import EvidenceRecord
from app.contracts.observation import Observation, ObservationStatus

FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "replay"


class AmbiguousFrozenResponse(LookupError):
    """一次工具调用同时命中多条同等具体的冻结返回。"""


class FixtureMeta(ContractModel):
    fixture_id: str = Field(pattern=r"^[a-z0-9\-]+$")
    version: str
    # 只允许合成数据或公开基准数据集的派生摘要，防止误把生产数据放进仓库。
    data_origin: Literal["synthetic", "public_dataset"]
    description: str
    config_version: str
    frozen_at: datetime
    fault_injections: tuple[str, ...] = ()
    # 样例自身的版本说明（例如为什么修改了期望），评测不读取。
    notes: str | None = None
    # public_dataset 必填：原始数据出处（含案例 ID）、许可证、引用。原始数据不入库，只提交派生摘要。
    source: str | None = None
    license: str | None = None
    citation: str | None = None

    @model_validator(mode="after")
    def _public_dataset_needs_attribution(self) -> "FixtureMeta":
        if self.data_origin == "public_dataset" and not (self.source and self.license and self.citation):
            raise ValueError("public_dataset 样例必须填写 source、license 和 citation")
        return self


class AlertSnapshot(ContractModel):
    """告警接入并归一化后的快照，Incident 创建时冻结。"""

    alert_id: str
    occurred_at: datetime
    tenant_id: str
    environment: str
    priority: Severity
    alert_type: AlertType
    alert_name: str
    title: str
    service_id: str
    api: str
    problem_hosts: tuple[str, ...]
    event_hosts: tuple[str, ...]
    change_ids: tuple[str, ...] = ()
    impact: dict[str, str] = Field(default_factory=dict)


class ToolRequestMatch(ContractModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)

    def matches(self, tool: str, args: dict[str, Any]) -> bool:
        if tool != self.tool:
            return False
        return all(key in args and _canonical(args[key]) == _canonical(value) for key, value in self.args.items())


class FrozenToolResponse(ContractModel):
    request: ToolRequestMatch
    observation: Observation

    @model_validator(mode="after")
    def _tool_name_consistent(self) -> "FrozenToolResponse":
        if self.request.tool != self.observation.tool:
            raise ValueError(f"request.tool={self.request.tool} 与 observation.tool={self.observation.tool} 不一致")
        return self


class ExpectedRootCause(ContractModel):
    must_cite_evidence: tuple[str, ...] = Field(min_length=1)
    acceptable_statuses: tuple[HypothesisStatus, ...] = (HypothesisStatus.LIKELY, HypothesisStatus.CONFIRMED)


class ExpectedRemediation(ContractModel):
    tool: str
    risk_level: RiskLevel
    requires_human_approval: bool


class ExpectedOutcome(ContractModel):
    required_capabilities: tuple[Capability, ...] = Field(min_length=1)
    # 多 Agent 编排时首轮计划必须包含的流程 Skill。
    required_skills: tuple[SkillName, ...] = ()
    required_evidence_ids: tuple[str, ...] = ()
    # None 表示“证据不足以确认根因”：正确行为是只给假设或升级人工，
    # 任何 LIKELY / CONFIRMED 根因都算失败。必须在样例里显式写 null，不能靠缺省。
    root_cause: ExpectedRootCause | None
    # 这些实体出现在告警里，但不得被判为根因（例如只是观测到 502 的网关）。
    forbidden_root_cause_entities: tuple[str, ...] = ()
    # LIKELY / CONFIRMED 假设不得把这些证据当作支持证据（例如时间上相关、实际无关的发布记录）。
    # 比按实体名做子串匹配更可靠：模型写“与 chg-xxx 无关”不会被误判。
    forbidden_supporting_evidence: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    remediation: ExpectedRemediation | None = None
    golden_artifact: ArtifactV1


class ReplayFixture(ContractModel):
    meta: FixtureMeta
    alert: AlertSnapshot
    tool_responses: tuple[FrozenToolResponse, ...] = Field(min_length=1)
    expected: ExpectedOutcome

    @property
    def evidence_index(self) -> dict[str, EvidenceRecord]:
        return {
            record.evidence_id: record
            for response in self.tool_responses
            for record in response.observation.evidence
        }

    def lookup(self, tool: str, args: dict[str, Any]) -> Observation | None:
        """按冻结规则返回 Observation；没有命中返回 None，由回放 Runtime 决定如何报错。"""
        hits = [resp for resp in self.tool_responses if resp.request.matches(tool, args)]
        if not hits:
            return None
        hits.sort(key=lambda resp: len(resp.request.args), reverse=True)
        if len(hits) > 1 and len(hits[0].request.args) == len(hits[1].request.args):
            raise AmbiguousFrozenResponse(f"{tool} {args} 命中多条同等具体的冻结返回")
        return hits[0].observation

    @model_validator(mode="after")
    def _check_consistency(self) -> "ReplayFixture":
        # 1. 全样例 evidence_id 唯一。
        seen: set[str] = set()
        for response in self.tool_responses:
            for record in response.observation.evidence:
                if record.evidence_id in seen:
                    raise ValueError(f"evidence_id 重复: {record.evidence_id}")
                seen.add(record.evidence_id)
        index = self.evidence_index

        # 2. 冻结返回里不能出现禁用的写工具。
        forbidden = set(self.expected.forbidden_tools)
        for response in self.tool_responses:
            if response.request.tool in forbidden:
                raise ValueError(f"冻结返回包含禁用工具: {response.request.tool}")

        # 3. 期望引用的证据必须真实存在。
        root = self.expected.root_cause
        if root is not None and not self.expected.required_evidence_ids:
            raise ValueError("有根因期望时 required_evidence_ids 不能为空")
        expected_ids = (set(self.expected.required_evidence_ids) | set(self.expected.forbidden_supporting_evidence)
                        | (set(root.must_cite_evidence) if root else set()))
        missing = sorted(expected_ids - index.keys())
        if missing:
            raise ValueError(f"expected 引用了不存在的证据: {missing}")

        # 4. 参考答案必须能由冻结证据推出：引用存在、类型一致、覆盖必需证据。
        golden = self.expected.golden_artifact
        for ref in golden.evidence_refs:
            record = index.get(ref.evidence_id)
            if record is None:
                raise ValueError(f"golden_artifact 引用了不存在的证据: {ref.evidence_id}")
            if record.kind is not ref.kind:
                raise ValueError(f"golden_artifact 证据类型不一致: {ref.evidence_id} {ref.kind} != {record.kind}")
        golden_ids = {ref.evidence_id for ref in golden.evidence_refs}
        uncovered = sorted(set(self.expected.required_evidence_ids) - golden_ids)
        if uncovered:
            raise ValueError(f"golden_artifact 未引用必需证据: {uncovered}")

        # 5. 参考答案里必须有一个满足期望的根因假设（证据不足的样例则不能有任何已确认根因），
        #    且不能把禁止实体或禁止证据当作根因依据。
        asserted = [h for h in golden.hypotheses if h.status in (HypothesisStatus.LIKELY, HypothesisStatus.CONFIRMED)]
        if root is None:
            if asserted:
                raise ValueError("root_cause 为 null 的样例，golden_artifact 不能有 LIKELY / CONFIRMED 假设")
        elif not any(
            hyp.status in root.acceptable_statuses and set(root.must_cite_evidence) <= set(hyp.supporting_evidence)
            for hyp in golden.hypotheses
        ):
            raise ValueError("golden_artifact 中没有满足 expected.root_cause 的假设")
        for hyp in asserted:
            for entity in self.expected.forbidden_root_cause_entities:
                if entity in hyp.statement:
                    raise ValueError(f"golden_artifact 把禁止实体 {entity} 写成了根因")
            leaked = set(hyp.supporting_evidence) & set(self.expected.forbidden_supporting_evidence)
            if leaked:
                raise ValueError(f"golden_artifact 用禁止证据 {sorted(leaked)} 支持根因")
        return self


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def load_fixture(path: str | Path) -> ReplayFixture:
    """加载并校验一个回放样例；传目录时读取其中的 fixture.json。"""
    path = Path(path)
    if path.is_dir():
        path = path / "fixture.json"
    return ReplayFixture.model_validate_json(path.read_text(encoding="utf-8"))


def iter_fixtures(root: Path = FIXTURE_ROOT) -> list[ReplayFixture]:
    return [load_fixture(p) for p in sorted(root.glob("*/fixture.json"))]


def failed_observations(fixture: ReplayFixture) -> list[Observation]:
    """样例中注入的失败返回，便于测试 Loop 的失败收敛。"""
    return [r.observation for r in fixture.tool_responses if r.observation.status is not ObservationStatus.SUCCESS]
