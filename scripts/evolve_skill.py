"""Skill 自进化命令行：提出候选 → 离线门槛 → 人工审批 → 灰度 → 转正 / 回滚。

    python scripts/evolve_skill.py status
    python scripts/evolve_skill.py propose --skill host --batches target/llm-replay/<batch> ...
    python scripts/evolve_skill.py gate --version host-alert-skill@1.2.0 --runs 10
    python scripts/evolve_skill.py approve --version ... --approver alice --role skill_owner [--reject] --comment ...
    python scripts/evolve_skill.py canary --version ... --percent 10 --actor alice
    python scripts/evolve_skill.py promote|rollback --version ... --actor alice --reason ...

propose 和 gate 会调用 DeepSeek（产生费用）；状态变化都写入 skills/evolution/registry.json。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.contracts.decision import SkillName  # noqa: E402
from app.contracts.replay import FIXTURE_ROOT, iter_fixtures  # noqa: E402
from app.evolution.gate import InfraFailure, run_gate  # noqa: E402
from app.evolution.proposer import HOLDOUT_ROOT, CandidateRejected, collect_failures, propose_prompt  # noqa: E402
from app.evolution.registry import SkillRegistry  # noqa: E402


def _client(settings):
    from app.orchestration.llm import DeepSeekClient, UsageMeter
    meter = UsageMeter()
    return DeepSeekClient(settings, meter=meter), meter


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    pr = sub.add_parser("propose"); pr.add_argument("--skill", required=True, choices=[s.value for s in SkillName])
    pr.add_argument("--batches", nargs="+", required=True, type=Path)
    g = sub.add_parser("gate"); g.add_argument("--version", required=True); g.add_argument("--runs", type=int, default=10)
    a = sub.add_parser("approve")
    for arg in ("--version", "--approver", "--role", "--comment"):
        a.add_argument(arg, required=True)
    a.add_argument("--reject", action="store_true")
    c = sub.add_parser("canary"); c.add_argument("--version", required=True); c.add_argument("--percent", type=int, required=True)
    c.add_argument("--actor", required=True)
    for name in ("promote", "rollback"):
        x = sub.add_parser(name)
        for arg in ("--version", "--actor", "--reason"):
            x.add_argument(arg, required=True)
    args = p.parse_args()
    reg = SkillRegistry()

    if args.cmd == "status":
        for v in sorted(reg.versions.values(), key=lambda v: (v.skill.value, v.version)):
            gates = ", ".join(f"{g.dataset}:{'通过' if g.passed else '未通过'}{'' if g.applicable else '(不适用)'}"
                              for g in v.gates)
            print(f"{v.version:32s} {v.status.value:12s} 灰度 {v.canary_percent:>2}%  {gates}")
        return 0
    if args.cmd in ("propose", "gate"):
        from app.core.config import Settings
        settings = Settings()
        client, meter = _client(settings)
    if args.cmd == "propose":
        skill = SkillName(args.skill)
        failures = collect_failures(args.batches, skill)
        print(f"开发集失败 {len(failures)} 次（只读开发集，不读留出集）")
        parent = reg.active(skill)
        try:
            prompt, rationale, changed = propose_prompt(client, model=settings.deepseek_model, skill=skill,
                                                        parent_prompt=parent.prompt, failures=failures)
        except CandidateRejected as exc:
            print(f"候选被防过拟合检查拒绝：{exc}")
            return 1
        print(f"提出者说明：{rationale}\n估算费用 ¥{meter.estimated_cost_cny:.4f}")
        if not changed:
            print("提出者认为这些失败不是该 Skill 能解决的，未生成候选。")
            return 0
        v = reg.propose(skill, prompt, rationale=rationale,
                        source_failures=tuple(f"{f.fixture_id}/{f.run}" for f in failures), proposer="skill-evolver")
        print(f"候选 {v.version} 已登记（CANDIDATE）")
        return 0
    if args.cmd == "gate":
        from app.orchestration.llm import deepseek_loop_factory
        v = reg.get(args.version)
        loop_factory = deepseek_loop_factory(client, settings)
        for dataset, root in (("dev", FIXTURE_ROOT), ("holdout", HOLDOUT_ROOT)):
            try:
                result = run_gate(dataset, iter_fixtures(root), v.skill, v.parent, v.version, args.runs, loop_factory)
            except InfraFailure as exc:
                print(f"基础设施失败，中止评测，不记录门槛结果：{exc}", file=sys.stderr)
                return 2
            v = reg.record_gate(v.version, result)
            print(f"[{dataset}] {'通过' if result.passed else '未通过'}{'' if result.applicable else '（不适用）'}：{result.detail}")
            print(f"  当前状态 {v.status.value}，累计估算费用 ¥{meter.estimated_cost_cny:.3f}")
            if not result.passed:
                return 1
        return 0
    if args.cmd == "approve":
        v = reg.approve(args.version, approver=args.approver, roles=frozenset({args.role}), approve=not args.reject,
                        comment=args.comment)
    elif args.cmd == "canary":
        v = reg.start_canary(args.version, percent=args.percent, actor=args.actor)
    elif args.cmd == "promote":
        v = reg.promote(args.version, actor=args.actor, reason=args.reason)
    else:
        v = reg.rollback(args.version, actor=args.actor, reason=args.reason)
    print(f"{v.version} -> {v.status.value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
