"""从开发集回放失败中归纳，生成 Skill 提示词候选。

防过拟合（候选被拒的硬条件，不交给模型自觉）：
- 只能用开发集（fixtures/replay）的失败，不能读取留出集；
- 候选不能出现任何样例专属标识（证据 ID、服务名、主机名、变更单号、告警名）——除非父版本里本来就有；
- 必须保留角色声明（第一行），长度不超过父版本的 1.6 倍且不超过 4000 字。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from app.contracts.decision import SkillName
from app.contracts.replay import FIXTURE_ROOT, iter_fixtures
from app.orchestration import route

HOLDOUT_ROOT = FIXTURE_ROOT.parent / "holdout"


class CandidateRejected(ValueError):
    pass


@dataclass(frozen=True)
class FailureCase:
    fixture_id: str
    run: str
    failed_checks: tuple[str, ...]
    hypotheses: tuple[str, ...]          # 最终报告里的假设（id/状态/支持证据）

    def render(self) -> str:
        return f"- 样例类型失败：{'; '.join(self.failed_checks)}\n  报告假设：{' | '.join(self.hypotheses) or '无'}"


def collect_failures(batch_dirs: list[Path], skill: SkillName) -> list[FailureCase]:
    """只收集开发集、且路由会用到该 Skill 的样例的失败运行。"""
    dev = {f.meta.fixture_id: f for f in iter_fixtures(FIXTURE_ROOT)}
    cases = []
    for run_dir in sorted(d for b in batch_dirs for d in b.glob("run-*")):
        result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        fixture_id = next((fid for fid, f in dev.items() if result["incident_id"] == f"inc-{f.alert.alert_id}"), None)
        if fixture_id is None or skill not in route(dev[fixture_id].alert).required:
            continue
        failed = tuple(f"{c['name']}:{c['detail'][:80]}" for scope in result["checks"].values()
                       for c in scope if not c["passed"])
        if not failed:
            continue
        report = run_dir / "final_report.json"
        hyps = ()
        if report.exists():
            data = json.loads(report.read_text(encoding="utf-8"))
            hyps = tuple(f"{h['status']} 支持{h['supporting_evidence']}" for h in data["hypotheses"])
        cases.append(FailureCase(fixture_id, run_dir.name, failed, hyps))
    return cases


def fixture_identifiers() -> set[str]:
    """所有样例（开发 + 留出）里的专属标识：候选提示词出现它们就说明在“背答案”。"""
    ids: set[str] = set()
    for root in (FIXTURE_ROOT, HOLDOUT_ROOT):
        if not root.exists():
            continue
        for f in iter_fixtures(root):
            a = f.alert
            ids |= {a.service_id, a.alert_name, *a.problem_hosts, *a.event_hosts, *a.change_ids}
            ids |= set(f.evidence_index)
    return {i for i in ids if len(i) >= 6}


def check_candidate(parent_prompt: str, candidate: str) -> None:
    first = parent_prompt.strip().splitlines()[0]
    if not candidate.strip().startswith(first[:20]):
        raise CandidateRejected("候选必须保留父版本的角色声明（第一行）")
    if len(candidate) > min(4000, int(len(parent_prompt) * 1.6) + 200):
        raise CandidateRejected("候选过长（>1.6 倍父版本或 >4000 字）")
    leaked = sorted(i for i in fixture_identifiers() if i in candidate and i not in parent_prompt)
    if leaked:
        raise CandidateRejected(f"候选包含样例专属标识，疑似过拟合：{leaked[:5]}")


PROPOSER_SYSTEM = """你负责改进一个告警诊断 Skill 的提示词。你会看到当前提示词和一批离线回放失败的摘要。
要求：
- 只写通用的排查方法和输出规范，不要写任何具体的服务名、主机名、证据 ID、变更单号或数值；
- 在保留原有内容的基础上做最小修改（新增或改写 1–3 条规则），第一行角色声明保持不变；
- 如果失败不是这个 Skill 能解决的（例如属于汇总或格式问题），在 rationale 中说明，并返回原提示词不变。
只输出 JSON：{"prompt": "完整的新提示词", "rationale": "为什么这样改，对应哪些失败", "changed": true|false}"""


def propose_prompt(client, *, model: str, skill: SkillName, parent_prompt: str,
                   failures: list[FailureCase]) -> tuple[str, str, bool]:
    if not failures:
        raise CandidateRejected("没有开发集失败可供归纳")
    user = (f"Skill：{skill.value}\n\n当前提示词：\n{parent_prompt}\n\n离线回放失败（共 {len(failures)} 次）：\n"
            + "\n".join(f.render() for f in failures[:20]))
    reply = client.complete_json([{"role": "system", "content": PROPOSER_SYSTEM}, {"role": "user", "content": user}],
                                 model=model, max_tokens=2000, temperature=0.2, agent="skill-evolver")
    data = json.loads(reply.content)
    prompt, rationale, changed = str(data["prompt"]).strip(), str(data.get("rationale", "")), bool(data.get("changed"))
    if changed:
        check_candidate(parent_prompt, prompt)
    return prompt, rationale, changed
