"""Skill 自进化：版本注册表与状态机（文档 13.8）。

    CANDIDATE --离线评测全部通过--> EVALUATED --人工审批--> APPROVED --开启灰度--> CANARY --转正--> ACTIVE
        |                               |                                         |            |
        +--评测不通过--> REJECTED        +--审批拒绝--> REJECTED                    +--回滚------+--> ROLLED_BACK（父版本恢复 ACTIVE）

约束（都在这里强制，不靠调用方自觉）：
- 候选只能改 Skill 段提示词；全局底线、输出契约、工具白名单和预算不在进化范围内；
- 必须通过开发集和留出集两道离线门槛才能进入审批；
- 审批人不能是提出者（四眼原则），且必须具备 skill_owner 或 oncall_lead 角色；
- 每个 Skill 同时最多一个灰度版本；灰度路由按 Incident ID 哈希，同一 Incident 始终落在同一版本；
- 所有状态变化追加到 history，注册表文件即审计记录。
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from pydantic import Field

from app.contracts.common import ContractModel
from app.contracts.decision import SkillName
from app.orchestration.prompts import PROMPT_OVERRIDES, SKILL_PROMPTS
from app.orchestration.tools import EXTRA_PROFILES, SKILL_PROFILES, AgentProfile

APPROVER_ROLES = frozenset({"skill_owner", "oncall_lead"})
REQUIRED_GATES = ("dev", "holdout")
DEFAULT_PATH = Path(__file__).resolve().parents[2] / "skills" / "evolution" / "registry.json"


class VersionStatus(str, Enum):
    CANDIDATE = "CANDIDATE"
    EVALUATED = "EVALUATED"
    APPROVED = "APPROVED"
    CANARY = "CANARY"
    ACTIVE = "ACTIVE"
    REJECTED = "REJECTED"
    ROLLED_BACK = "ROLLED_BACK"
    RETIRED = "RETIRED"


class GateResult(ContractModel):
    dataset: str                       # dev / holdout
    fixtures: tuple[str, ...]
    baseline_pass: int
    candidate_pass: int
    runs: int                          # 每个版本的运行次数
    passed: bool
    detail: str = ""
    applicable: bool = True            # 留出集里没有用到该 Skill 的样例时，门槛记为不适用（并如实记录）


class HistoryEvent(ContractModel):
    at: datetime
    actor: str
    action: str
    detail: str = ""


class SkillVersion(ContractModel):
    skill: SkillName
    version: str
    parent: str | None
    prompt: str = Field(min_length=20, max_length=4000)
    rationale: str = ""
    source_failures: tuple[str, ...] = ()
    proposer: str = "seed"
    status: VersionStatus
    canary_percent: int = Field(default=0, ge=0, le=100)
    gates: tuple[GateResult, ...] = ()
    history: tuple[HistoryEvent, ...] = ()


class EvolutionError(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _bump(version: str) -> str:
    name, num = version.split("@")
    major, minor, _ = (int(x) for x in num.split("."))
    return f"{name}@{major}.{minor + 1}.0"


class SkillRegistry:
    def __init__(self, path: Path | None = DEFAULT_PATH, *, clock=_now):
        self.path = path
        self.clock = clock
        self._lock = threading.RLock()
        self.versions: dict[str, SkillVersion] = {}
        if path is not None and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            self.versions = {v["version"]: SkillVersion.model_validate(v) for v in data["versions"]}
        for skill, profile in SKILL_PROFILES.items():  # 代码里的版本作为激活版本；代码发布了新版本时同步过来
            if profile.skill_version in self.versions:
                continue
            previous = next((v for v in self.versions.values() if v.skill is skill and v.status is VersionStatus.ACTIVE), None)
            if previous is not None:
                self.versions[previous.version] = previous.model_copy(update={
                    "status": VersionStatus.RETIRED, "history": (*previous.history, HistoryEvent(
                        at=clock(), actor="code-release", action="retire", detail=f"代码发布 {profile.skill_version}"))})
            self.versions[profile.skill_version] = SkillVersion(
                skill=skill, version=profile.skill_version, parent=previous.version if previous else None,
                prompt=SKILL_PROMPTS[skill], status=VersionStatus.ACTIVE,
                history=(HistoryEvent(at=clock(), actor="code-release" if previous else "seed",
                                      action="code_release" if previous else "seed"),))
        for v in self.versions.values():
            self._register(v)

    # ------------------------------------------------------------ 查询

    def active(self, skill: SkillName) -> SkillVersion:
        return next(v for v in self.versions.values() if v.skill is skill and v.status is VersionStatus.ACTIVE)

    def canary(self, skill: SkillName) -> SkillVersion | None:
        return next((v for v in self.versions.values() if v.skill is skill and v.status is VersionStatus.CANARY), None)

    def get(self, version: str) -> SkillVersion:
        if version not in self.versions:
            raise EvolutionError(f"版本不存在: {version}")
        return self.versions[version]

    def route(self, incident_id: str, profile: AgentProfile) -> AgentProfile:
        """IncidentOrchestrator.skill_router：激活版本或（按哈希命中灰度比例时）灰度版本。"""
        skill = next((s for s, p in SKILL_PROFILES.items() if p.name == profile.name), None)
        if skill is None:
            return profile
        canary = self.canary(skill)
        chosen = self.active(skill)
        if canary is not None:
            bucket = int(hashlib.sha256(f"{incident_id}|{canary.version}".encode()).hexdigest(), 16) % 100
            if bucket < canary.canary_percent:
                chosen = canary
        return replace(profile, skill_version=chosen.version)

    # ------------------------------------------------------------ 状态变化

    def propose(self, skill: SkillName, prompt: str, *, rationale: str, source_failures: tuple[str, ...],
                proposer: str) -> SkillVersion:
        with self._lock:
            parent = self.active(skill)
            if any(v.skill is skill and v.status in (VersionStatus.CANDIDATE, VersionStatus.EVALUATED,
                                                     VersionStatus.APPROVED, VersionStatus.CANARY)
                   for v in self.versions.values()):
                raise EvolutionError(f"{skill.value} 已有进行中的候选版本，先完成或拒绝它")
            version = _bump(max((v.version for v in self.versions.values() if v.skill is skill),
                                key=lambda x: tuple(int(n) for n in x.split("@")[1].split("."))))
            cand = SkillVersion(skill=skill, version=version, parent=parent.version, prompt=prompt.strip(),
                                rationale=rationale, source_failures=source_failures, proposer=proposer,
                                status=VersionStatus.CANDIDATE)
            return self._save(cand, proposer, "propose", rationale[:200])

    def record_gate(self, version: str, gate: GateResult) -> SkillVersion:
        with self._lock:
            v = self._expect(version, VersionStatus.CANDIDATE)
            v = v.model_copy(update={"gates": (*[g for g in v.gates if g.dataset != gate.dataset], gate)})
            if not gate.passed:
                v = v.model_copy(update={"status": VersionStatus.REJECTED})
                return self._save(v, "gate", f"gate_failed:{gate.dataset}", gate.detail)
            if all(any(g.dataset == d and g.passed for g in v.gates) for d in REQUIRED_GATES):
                v = v.model_copy(update={"status": VersionStatus.EVALUATED})
            return self._save(v, "gate", f"gate_passed:{gate.dataset}", gate.detail)

    def approve(self, version: str, *, approver: str, roles: frozenset[str], approve: bool, comment: str) -> SkillVersion:
        with self._lock:
            v = self._expect(version, VersionStatus.EVALUATED)
            if approver == v.proposer:
                raise EvolutionError("审批人不能是候选的提出者")
            if not roles & APPROVER_ROLES:
                raise EvolutionError(f"审批人需要 {sorted(APPROVER_ROLES)} 之一")
            status = VersionStatus.APPROVED if approve else VersionStatus.REJECTED
            return self._save(v.model_copy(update={"status": status}), approver,
                              "approve" if approve else "reject", comment)

    def start_canary(self, version: str, *, percent: int, actor: str) -> SkillVersion:
        with self._lock:
            v = self._expect(version, VersionStatus.APPROVED)
            if not 1 <= percent <= 50:
                raise EvolutionError("灰度比例必须在 1%-50% 之间；全量请走转正")
            return self._save(v.model_copy(update={"status": VersionStatus.CANARY, "canary_percent": percent}),
                              actor, "start_canary", f"{percent}%")

    def promote(self, version: str, *, actor: str, reason: str) -> SkillVersion:
        with self._lock:
            v = self._expect(version, VersionStatus.CANARY)
            old = self.active(v.skill)
            self._save(old.model_copy(update={"status": VersionStatus.RETIRED}), actor, "retire", f"由 {version} 取代")
            return self._save(v.model_copy(update={"status": VersionStatus.ACTIVE, "canary_percent": 0}),
                              actor, "promote", reason)

    def rollback(self, version: str, *, actor: str, reason: str) -> SkillVersion:
        """灰度或已激活的版本回滚：该版本标为 ROLLED_BACK，父版本恢复为激活。"""
        with self._lock:
            v = self.get(version)
            if v.status not in (VersionStatus.CANARY, VersionStatus.ACTIVE):
                raise EvolutionError(f"{version} 状态为 {v.status.value}，不能回滚")
            if v.status is VersionStatus.ACTIVE:
                if v.parent is None:
                    raise EvolutionError("初始版本没有可回滚的父版本")
                parent = self.get(v.parent)
                self._save(parent.model_copy(update={"status": VersionStatus.ACTIVE}), actor, "restore", reason)
            return self._save(v.model_copy(update={"status": VersionStatus.ROLLED_BACK, "canary_percent": 0}),
                              actor, "rollback", reason)

    # ------------------------------------------------------------ 内部

    def _expect(self, version: str, status: VersionStatus) -> SkillVersion:
        v = self.get(version)
        if v.status is not status:
            raise EvolutionError(f"{version} 当前为 {v.status.value}，此操作要求 {status.value}")
        return v

    def _save(self, v: SkillVersion, actor: str, action: str, detail: str) -> SkillVersion:
        v = v.model_copy(update={"history": (*v.history, HistoryEvent(at=self.clock(), actor=actor, action=action,
                                                                         detail=detail))})
        self.versions[v.version] = v
        self._register(v)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"versions": [json.loads(x.model_dump_json()) for x in
                                    sorted(self.versions.values(), key=lambda x: (x.skill.value, x.version))]}
            self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return v

    @staticmethod
    def _register(v: SkillVersion) -> None:
        """让编排层能解析该版本：Profile 复用代码里的白名单和预算，只换版本号和 Skill 段提示词。"""
        base = SKILL_PROFILES[v.skill]
        if v.version != base.skill_version:
            EXTRA_PROFILES[v.version] = replace(base, skill_version=v.version)
        PROMPT_OVERRIDES[v.version] = v.prompt
