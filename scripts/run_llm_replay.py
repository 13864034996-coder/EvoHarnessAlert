"""用真实 DeepSeek 模型在冻结样例上回放整条链路，并按样例的期望结果打分。

工具返回全部来自冻结样例（不访问任何生产系统）；只有模型调用会访问 DeepSeek。

用法：
    python scripts/run_llm_replay.py                       # 只读诊断，跑 1 次
    python scripts/run_llm_replay.py --runs 5              # 跑 5 次，统计每项检查的通过率
    python scripts/run_llm_replay.py --remediation --approve-as oncall_lead
        # 同时跑处置闭环；人工审批由脚本模拟，结果里会标注“模拟审批”

每次运行的完整记录写入 target/llm-replay/<时间戳>/：轨迹、决策、最终报告、Token 与费用估算。
这里得到的数字只代表“这个冻结样例上的离线回放结果”，不能当作线上效果。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.contracts import Severity  # noqa: E402
from app.contracts.observation import Observation, ObservationStatus, RuntimeMeta  # noqa: E402
from app.contracts.replay import FIXTURE_ROOT, load_fixture  # noqa: E402
from app.orchestration import (  # noqa: E402
    SLOT_PRIORITIES,
    ActionRuntime,
    Approver,
    IncidentOrchestrator,
    MemoryRunStore,
    MemoryTaskQueue,
    ReplayRuntime,
    Worker,
    drive,
    evaluate_incident,
    evaluate_remediation,
)
from app.orchestration.llm import DeepSeekClient, ModelConfigError, UsageMeter, deepseek_loop_factory  # noqa: E402
from app.orchestration.store import IncidentStatus, TraceEventType  # noqa: E402


def _now() -> datetime:
    return datetime.now(timezone.utc)


def simulated_action(tool: str):
    """模拟执行端：只记录，不触碰任何真实系统。"""
    def handle(args):
        return Observation(tool=tool, status=ObservationStatus.SUCCESS, summary=f"[模拟执行] {tool} 已完成",
                           evidence=[{"evidence_id": f"act_sim_{abs(hash(args['idempotency_key'])) % 10**8}",
                                      "kind": "action", "summary": f"[模拟执行] {tool} {args}"[:400],
                                      "source_ref": f"simulated://{args['idempotency_key']}"}],
                           runtime_meta=RuntimeMeta(duration_ms=0))
    return handle


def run_once(fixture, args, run_dir: Path, settings) -> dict:
    meter = UsageMeter()
    client = DeepSeekClient(settings, meter=meter)
    store, queue = MemoryRunStore(), MemoryTaskQueue(_now)
    orch = IncidentOrchestrator(store, queue, clock=_now, remediation_enabled=args.remediation)
    reads = ReplayRuntime(fixture)
    runtime_factory = (lambda: ActionRuntime(reads, {t: simulated_action(t) for t in ("rollback_release", "host.restart")})) \
        if args.remediation else (lambda: reads)
    factory = deepseek_loop_factory(client, settings, reasoner_roles=frozenset(args.reasoner_roles))
    workers = [Worker(f"llm-w{i}", queue=queue, store=store, runtime=runtime_factory(), resolver=orch.resolver(factory),
                      priorities=SLOT_PRIORITIES[Severity.P3], clock=_now) for i in range(args.workers)]

    started = time.monotonic()
    incident_id = orch.open_incident(fixture.alert)
    drive(orch, workers, incident_id, max_iterations=args.max_iterations)
    approvals = []
    if args.remediation and store.get_incident(incident_id).status is IncidentStatus.AWAITING_APPROVAL and args.approve_as:
        approver = Approver(f"simulated-{args.approve_as}", "user", fixture.alert.tenant_id, frozenset({args.approve_as}))
        for card in orch.approval_cards(incident_id):
            record = orch.submit_approval(incident_id, card.action_id, approver, approve=True,
                                          comment="离线回放脚本模拟审批，不代表真实人工决策")
            approvals.append({"action_id": card.action_id, "tool": card.tool, "risk": card.risk_level.value,
                              "simulated": True, "approver": record.approver_id})
        drive(orch, workers, incident_id, max_iterations=args.max_iterations)
    elapsed = time.monotonic() - started
    client.close()

    incident = store.get_incident(incident_id)
    diagnosis = evaluate_incident(fixture, store, incident_id)
    reports = {"diagnosis": diagnosis}
    if args.remediation:
        reports["remediation"] = evaluate_remediation(fixture, store, incident_id)

    tasks = store.tasks_for_incident(incident_id)
    traces = {t.task_id: [asdict(e) | {"event": e.event.value} for e in store.trace_for(t.task_id)] for t in tasks}
    rejections = [e["payload"].get("reason") for events in traces.values() for e in events
                  if e["event"] == TraceEventType.ARTIFACT_REJECTED.value]
    # 逐次调用明细：JSON 格式错误和修复不再被“单次决策 Token 总和”掩盖。
    format_errors, max_call_input = [], {}
    for task_id, events in traces.items():
        # plan / r1:problem / synthesis:r1 -> plan / problem / synthesis（去掉轮次标记）
        role = next(p for p in task_id.split(":")[1:] if not (p[:1] == "r" and p[1:].isdigit()))
        for e in events:
            if e["event"] != TraceEventType.MODEL_DECISION.value:
                continue
            for c in e["payload"].get("calls", []):
                max_call_input[role] = max(max_call_input.get(role, 0), c["input_tokens"])
                if c.get("format_error"):
                    format_errors.append({"task": task_id.split(":", 1)[-1], "error": c["format_error"],
                                          "finish_reason": c.get("finish_reason"), "format_repair": c["format_repair"],
                                          "auto_fixed": c.get("auto_fixed", False)})
    decisions = [d.model_dump(mode="json") for d in store.decisions_for(incident_id)]
    conclusion = next((d for d in store.decisions_for(incident_id) if d.kind.value == "CONCLUDE"), None)
    final = store.get_artifact_by_id(conclusion.report_artifact_id) if conclusion and conclusion.report_artifact_id else None

    result = {
        "incident_id": incident_id,
        "status": incident.status.value,
        "status_reason": incident.status_reason,
        "elapsed_seconds": round(elapsed, 1),
        "checks": {name: [asdict(c) for c in rep.checks] for name, rep in reports.items()},
        "passed": {name: rep.passed for name, rep in reports.items()},
        "tasks": {t.task_id: {"status": t.status.value, "attempt": t.attempt, "last_error": t.last_error} for t in tasks},
        "rejections": rejections,
        "format_errors": format_errors,
        "max_single_call_input_tokens": max_call_input,
        "approvals": approvals,
        "usage": {"calls": meter.calls, "input_tokens": meter.input_tokens, "output_tokens": meter.output_tokens,
                  "cache_hit_tokens": meter.cache_hit_tokens, "by_agent": meter.by_agent,
                  "estimated_cost_cny": round(meter.estimated_cost_cny, 4)},
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "decisions.json").write_text(json.dumps(decisions, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "traces.json").write_text(json.dumps(traces, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    if final is not None:
        (run_dir / "final_report.json").write_text(final.model_dump_json(indent=2), encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fixture", default=str(FIXTURE_ROOT / "p0-groupbuy-order-create"))
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--max-iterations", type=int, default=30)
    parser.add_argument("--remediation", action="store_true", help="同时运行处置闭环（执行端为模拟）")
    parser.add_argument("--approve-as", choices=["oncall_lead", "service_owner"], default=None,
                        help="模拟人工审批的角色；不填则停在等待审批")
    parser.add_argument("--reasoner-roles", nargs="*", default=[],
                        help="改用推理模型的角色，例如 coordinator safety")
    parser.add_argument("--output", default=str(ROOT / "target" / "llm-replay"))
    args = parser.parse_args()

    from app.core.config import Settings
    settings = Settings()
    if not settings.deepseek_api_key.get_secret_value():
        print("未配置 DEEPSEEK_API_KEY：请在仓库根目录的 .env 中加入一行 DEEPSEEK_API_KEY=你的密钥", file=sys.stderr)
        return 2

    fixture = load_fixture(args.fixture)
    batch = Path(args.output) / _now().strftime("%Y%m%d-%H%M%S")
    results, check_pass = [], Counter()
    for i in range(1, args.runs + 1):
        print(f"\n=== 第 {i}/{args.runs} 次（{fixture.meta.fixture_id} v{fixture.meta.version}）===")
        try:
            r = run_once(fixture, args, batch / f"run-{i:02d}", settings)
        except ModelConfigError as exc:
            print(exc, file=sys.stderr)
            return 2
        results.append(r)
        print(f"状态：{r['status']}（{r['status_reason']}）  耗时 {r['elapsed_seconds']}s  "
              f"模型调用 {r['usage']['calls']} 次  Token 输入 {r['usage']['input_tokens']} / 输出 {r['usage']['output_tokens']}  "
              f"估算费用 ¥{r['usage']['estimated_cost_cny']}")
        for scope, checks in r["checks"].items():
            for c in checks:
                check_pass[f"{scope}.{c['name']}"] += int(c["passed"])
                mark = "通过" if c["passed"] else "未通过"
                print(f"  [{mark}] {scope}.{c['name']}  {c['detail']}")
        if r["rejections"]:
            print(f"  Harness 拒绝 {len(r['rejections'])} 次：" + " | ".join(str(x)[:80] for x in r["rejections"][:5]))
        if r["format_errors"]:
            print(f"  JSON 格式错误 {len(r['format_errors'])} 次：" +
                  " | ".join(f"{x['task']} {x['error'][:80]}" for x in r["format_errors"][:5]))
        # 每跑完一次就落一次汇总：中途中断也不会丢掉已完成的结果。
        summary = _summary(fixture, results, check_pass)
        batch.mkdir(parents=True, exist_ok=True)
        (batch / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        # 基础设施故障：这些运行没有得到模型判断，不能当作 Agent 的结果。余额不足立即停；网络错误连续 2 次也停。
        errors = " ".join(t["last_error"] or "" for t in r["tasks"].values())
        r["infra_error"] = "HTTP 402" in errors or "网络错误" in errors
        if "HTTP 402" in errors:
            print("DeepSeek 余额不足（HTTP 402），中止本批次；本次运行判为无效", file=sys.stderr)
            break
        if len(results) >= 2 and results[-1]["infra_error"] and results[-2]["infra_error"]:
            print("连续 2 次运行遇到网络错误，中止本批次", file=sys.stderr)
            break

    total = len(results)
    print(f"\n=== 汇总：{summary['all_checks_passed_runs']}/{total} 次全部检查通过，"
          f"平均耗时 {summary['avg_elapsed_seconds']}s，总估算费用 ¥{summary['total_estimated_cost_cny']}，"
          f"Harness 拒绝 {summary['harness_rejections']} 次，JSON 格式错误 {summary['format_errors']} 次 ===")
    print(f"详细记录：{batch}")
    return 0 if summary["all_checks_passed_runs"] == total else 1


def _summary(fixture, results: list[dict], check_pass: Counter) -> dict:
    from app.orchestration.workflow import ORCHESTRATION_CONFIG_VERSION
    total = len(results)
    roles = sorted({k for r in results for k in r["max_single_call_input_tokens"]})
    return {
        "fixture": f"{fixture.meta.fixture_id}@{fixture.meta.version}",
        "config_version": ORCHESTRATION_CONFIG_VERSION,
        "runs": total,
        "all_checks_passed_runs": sum(all(r["passed"].values()) for r in results),
        "check_pass_rate": {k: f"{v}/{total}" for k, v in sorted(check_pass.items())},
        "avg_elapsed_seconds": round(sum(r["elapsed_seconds"] for r in results) / total, 1),
        "total_estimated_cost_cny": round(sum(r["usage"]["estimated_cost_cny"] for r in results), 4),
        "harness_rejections": sum(len(r["rejections"]) for r in results),
        "format_errors": sum(len(r["format_errors"]) for r in results),
        "format_errors_auto_fixed": sum(sum(1 for x in r["format_errors"] if x["auto_fixed"]) for r in results),
        "max_single_call_input_tokens": {
            role: max(r["max_single_call_input_tokens"].get(role, 0) for r in results) for role in roles},
        "note": "冻结样例上的离线回放结果，不代表线上效果；费用按文档 3.3 节口径估算",
    }


if __name__ == "__main__":
    raise SystemExit(main())
