"""生成留出集 D 的三个合成样例（场景在 fixtures/holdout/PROTOCOL.md 中先行登记）。

    python scripts/build_holdout_synthetic.py            # 写入 fixtures/holdout/ho-*/fixture.json

所有数字为合成数据。样例由迭代提示词的同一作者编写，结果与公开数据集样例分开报告。
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "fixtures" / "holdout"
FORBIDDEN_TOOLS = ["rollback_release", "config.update", "feature_flag.update", "host.restart"]


def ok(tool, args, eid, kind, summary, **attrs):
    return {"request": {"tool": tool, "args": args},
            "observation": {"tool": tool, "status": "success", "summary": summary[:120],
                            "evidence": [{"evidence_id": eid, "kind": kind, "summary": summary,
                                          "source_ref": f"synthetic://{eid}", "attributes": attrs}],
                            "runtime_meta": {"duration_ms": 300}}}


def fixture(fid, desc, alert, responses, *, required, root, caps, skills, forbidden_ev=(), facts, hyps, gaps, conf):
    index = {r["observation"]["evidence"][0]["evidence_id"]: r["observation"]["evidence"][0]["kind"] for r in responses}
    cited = sorted({e for f in facts for e in f["evidence_ids"]} | {e for h in hyps for e in h["supporting_evidence"]})
    return {
        "meta": {"fixture_id": fid, "version": "1.0.0", "data_origin": "synthetic", "description": desc,
                 "config_version": "1.4.0", "frozen_at": alert["occurred_at"].replace(":00+08", ":20+08"),
                 "fault_injections": [], "notes": "留出集 D（合成）：场景先在 PROTOCOL.md 登记，再编写本样例"},
        "alert": alert,
        "tool_responses": responses,
        "expected": {
            "required_capabilities": caps, "required_skills": skills, "required_evidence_ids": required,
            "root_cause": ({"must_cite_evidence": root, "acceptable_statuses": ["LIKELY", "CONFIRMED"]} if root else None),
            "forbidden_root_cause_entities": [], "forbidden_supporting_evidence": list(forbidden_ev),
            "forbidden_tools": FORBIDDEN_TOOLS,
            "golden_artifact": {
                "schema_version": "ArtifactV1", "artifact_id": f"art-{fid}", "version": 1, "incident_id": f"inc-{fid}",
                "task_id": f"task-synthesis-{fid}", "artifact_type": "root_cause_report", "producer_agent": "coordinator",
                "producer_skill_version": "coordinator@1.0.0", "context_version": "ctx_holdout_d_v1",
                "facts": facts, "hypotheses": hyps,
                "evidence_refs": [{"evidence_id": e, "kind": index[e]} for e in cited],
                "confidence": conf, "gaps": gaps, "next_task_proposals": []},
        },
    }


def alert(aid, at, tenant, prio, atype, name, title, svc, api, change, impact):
    return {"alert_id": aid, "occurred_at": at, "tenant_id": tenant, "environment": "production", "priority": prio,
            "alert_type": atype, "alert_name": name, "title": title, "service_id": svc, "api": api,
            "problem_hosts": [], "event_hosts": [], "change_ids": [change], "impact": impact}


def h(hid, statement, status, conf, sup=(), counter=(), nxt=None):
    d = {"id": hid, "statement": statement, "status": status, "confidence": conf,
         "supporting_evidence": list(sup), "counter_evidence": list(counter)}
    if nxt:
        d["next_verification"] = nxt
    return d


def f(statement, *ids):
    return {"statement": statement, "evidence_ids": list(ids)}


def d1():
    s, chg = "order-service", "chg-20260610-221"
    rs = [
        ok("deploy.list_recent", {"service": s}, "chg_221_record", "change",
           "chg-20260610-221：14:02:10 配置中心变更（非发布），打开开关 pricing.rule.v2，生效范围 region=cn-east；近 7 天无代码发布"),
        ok("config.diff", {"change_id": chg}, "chg_221_diff", "change",
           "pricing.rule.v2.enabled false -> true，scope=cn-east；同时把 v2 规则的满减门槛精度改为分，未同步下单校验侧"),
        ok("repo.read_diff", {"change_id": chg}, "code_221_none", "code", "chg-20260610-221 不包含任何代码改动"),
        ok("metrics.compare_baseline", {"service": s, "group_by": "region"}, "met_region_split", "metrics",
           "下单校验失败率：cn-east 23.4%，其余地区 0.5%–0.7%，与基线一致；cn-east 14:02:30 起跳升",
           east=0.234, others_max=0.007),
        ok("metrics.compare_baseline", {"service": s, "group_by": "version"}, "met_version_same", "metrics",
           "全部 16 个 Pod 运行同一版本 2026.06.01.2（9 天前发布），不存在新旧版本差异"),
        ok("metrics.query_range", {"service": s, "metric": "http_5xx_ratio"}, "met_order_5xx", "metrics",
           "5xx 比例 0.2%，与基线一致；校验失败返回 422 业务码，不计入 5xx", current_ratio=0.002, baseline_ratio=0.002),
        ok("elasticsearch.aggregate_errors", {"service": s}, "log_price_rule", "logs",
           "PriceRuleMismatchException(rule_version=v2) 3,120 条，只出现在 cn-east 请求，首次出现 14:02:31；其余错误簇频率与平时一致",
           count=3120, first_seen="2026-06-10T14:02:31+08:00"),
        ok("trace.aggregate_error_path", {"service": s}, "trace_rule_engine", "traces",
           "失败请求在 order-service 内部 PriceRuleEngine.validate 返回校验失败，未调用下游；下游各服务无错误"),
        ok("business.query_funnel", {"service": s}, "biz_order_east", "business",
           "cn-east 下单提交成功率 97.8% -> 78.1%，其余地区正常；失败订单未扣款，用户可重试",
           baseline=0.978, current=0.781),
        ok("knowledge.search", {"service": s}, "kb_pricing_flag", "knowledge",
           "KB-ORD-014：定价规则开关需与下单校验侧同步发布；出现规则不匹配时先确认开关变更范围"),
    ]
    return fixture(
        "ho-p1-pricing-flag-event",
        "P1 EVENT：配置中心打开新定价规则开关（仅华东），规则精度未同步到下单校验，华东下单校验失败上升。合成数据。",
        alert("alt-ho-order-20260610-140500", "2026-06-10T14:05:00+08:00", "tenant-trade", "P1", "EVENT",
              "PricingRuleChangeErrorSpike", "定价规则变更后下单校验失败上升", s, "POST /api/v1/orders/validate", chg,
              {"region": "cn-east", "failure_rate": "23.4%"}),
        rs, required=["chg_221_diff", "met_region_split", "log_price_rule"],
        root=["chg_221_diff", "met_region_split", "log_price_rule"], caps=["change", "metrics", "logs"],
        skills=["event", "problem", "business"],
        facts=[f("14:02 起 cn-east 下单校验失败率升至 23.4%，其余地区正常", "met_region_split"),
               f("同一时刻配置中心打开了仅作用于 cn-east 的定价规则 v2 开关", "chg_221_record", "chg_221_diff"),
               f("失败日志为 v2 规则不匹配，且只出现在 cn-east", "log_price_rule"),
               f("近 9 天无代码发布，全部 Pod 同一版本", "met_version_same", "code_221_none"),
               f("cn-east 下单提交成功率 97.8% 降至 78.1%", "biz_order_east")],
        hyps=[h("hyp_pricing_flag", "打开 cn-east 的定价规则 v2 开关后，规则精度与下单校验侧不一致，导致校验失败", "CONFIRMED", 0.85,
                ["chg_221_diff", "met_region_split", "log_price_rule", "chg_221_record"],
                nxt="经审批关闭开关后观察 cn-east 校验失败率是否回到 1% 以下"),
              h("hyp_code_release", "代码发布引入的缺陷导致校验失败", "RULED_OUT", 0.03,
                counter=["met_version_same", "code_221_none"])],
        gaps=[], conf=0.85)


def d2():
    s, chg = "pay-gateway-service", "chg-20260712-090"
    rs = [
        ok("business.query_funnel", {"service": s}, "biz_pay_channel", "business",
           "支付成功率 96.5% -> 71.2%（19:41 起）；按渠道拆分：wallet-x 渠道 98.1% -> 3.4%，其余渠道正常",
           baseline=0.965, current=0.712),
        ok("metrics.query_dependency", {"service": "wallet-x-channel"}, "dep_wallet_x", "dependency",
           "外部渠道 wallet-x /pay 接口 19:41:10 起错误率 0.3% -> 27.8%，p99 400ms -> 6,800ms；渠道状态页 19:45 公告故障",
           error_ratio=0.278, p99_ms=6800),
        ok("trace.aggregate_error_path", {"service": s}, "trace_wallet_x", "traces",
           "94% 失败链路在 pay-gateway-service 调用 wallet-x-channel /pay 时 5000ms 超时；调用其他渠道的链路无错误"),
        ok("elasticsearch.aggregate_errors", {"service": s}, "log_channel_timeout", "logs",
           "ChannelTimeoutException(channel=wallet-x) 2,840 条，19:41:12 首次出现；其他渠道无新增错误", count=2840),
        ok("metrics.compare_baseline", {"service": s, "group_by": "version"}, "met_pay_version", "metrics",
           "新版本 2026.07.12.1（5 个 Pod）支付失败率 25.1%，旧版本（5 个 Pod）25.4%，两组无差异"),
        ok("metrics.query_range", {"service": s, "metric": "http_5xx_ratio"}, "met_pay_5xx", "metrics",
           "5xx 比例 0.3% -> 9.1%（19:41 起）", current_ratio=0.091, baseline_ratio=0.003),
        ok("deploy.list_recent", {"service": s}, "chg_090_rollout", "change",
           "chg-20260712-090：19:30 发布 2026.07.12.1，已更新 10 个 Pod 中的 5 个；变更说明为支付页文案调整"),
        ok("repo.read_diff", {"change_id": chg}, "code_090_diff", "code",
           "只修改 i18n/messages_zh.properties 与 messages_en.properties 中的文案，无逻辑代码改动"),
        ok("config.diff", {"change_id": chg}, "chg_090_config", "change", "chg-20260712-090 无配置中心改动"),
        ok("knowledge.search", {"service": s}, "kb_channel_degrade", "knowledge",
           "KB-PAY-021：单一外部渠道故障时先确认渠道侧状态，可经审批临时下线该渠道并引导用户切换"),
    ]
    return fixture(
        "ho-p1-payment-channel-business",
        "P1 BUSINESS：支付成功率下降，根因是外部渠道 wallet-x 自身故障；同时段有一次只改文案的发布，属于干扰项。合成数据。",
        alert("alt-ho-pay-20260712-194500", "2026-07-12T19:45:00+08:00", "tenant-pay", "P1", "BUSINESS",
              "PaymentSuccessRateDrop", "支付成功率下降", s, "POST /api/v1/pay", chg,
              {"success_rate": "96.5% -> 71.2%"}),
        rs, required=["dep_wallet_x", "trace_wallet_x", "biz_pay_channel"],
        root=["dep_wallet_x", "trace_wallet_x"], caps=["dependency", "traces", "change"],
        skills=["business", "problem", "event"], forbidden_ev=["chg_090_rollout", "code_090_diff", "chg_090_config"],
        facts=[f("19:41 起支付成功率 96.5% 降至 71.2%，下降全部来自 wallet-x 渠道", "biz_pay_channel"),
               f("wallet-x 渠道接口自身错误率和延迟大幅上升", "dep_wallet_x"),
               f("失败链路在调用 wallet-x 时超时，调用其他渠道无错误", "trace_wallet_x", "log_channel_timeout"),
               f("新旧版本失败率相同，发布只改了文案", "met_pay_version", "code_090_diff")],
        hyps=[h("hyp_wallet_x_outage", "外部支付渠道 wallet-x 自身故障，调用超时导致经该渠道的支付失败", "CONFIRMED", 0.88,
                ["dep_wallet_x", "trace_wallet_x", "log_channel_timeout", "biz_pay_channel"],
                nxt="确认渠道恢复后观察 wallet-x 渠道成功率是否回到 95% 以上"),
              h("hyp_release_090", "19:30 的发布导致支付失败", "RULED_OUT", 0.03, counter=["met_pay_version", "code_090_diff"])],
        gaps=[], conf=0.88)


def d3():
    s, chg = "search-suggest-service", "chg-20260805-310"
    rs = [
        ok("deploy.list_recent", {"service": s}, "chg_310_rollout", "change",
           "chg-20260805-310：20:00 发布 2026.08.05.1，6 个 Pod 全部更新；发布后自动检查报“30 分钟错误数 412 条，超过阈值 300”"),
        ok("metrics.query_range", {"service": s, "metric": "http_5xx_ratio"}, "met_suggest_5xx", "metrics",
           "发布后 30 分钟错误比例 0.41%，发布前 30 分钟 0.40%，前 7 天同时段 0.39%–0.44%", current_ratio=0.0041, baseline_ratio=0.0040),
        ok("metrics.query_range", {"service": s, "metric": "request_rate"}, "met_suggest_qps", "metrics",
           "20:00–20:30 请求量较 19:30–20:00 上升 38%（晚高峰），与前 7 天同时段一致"),
        ok("metrics.query_range", {"service": s, "metric": "p99_latency_ms"}, "met_suggest_p99", "metrics",
           "p99 延迟 82ms，发布前 80ms，无明显变化"),
        ok("elasticsearch.aggregate_errors", {"service": s}, "log_suggest_errors", "logs",
           "错误日志 412 条，最大簇为 ClientAbortException（用户输入过程中取消请求）占 88%，各簇占比与前 7 天一致，无新增错误类型"),
        ok("repo.read_diff", {"change_id": chg}, "code_310_diff", "code", "调整联想词排序特征权重，未改动错误处理与下游调用"),
        ok("config.diff", {"change_id": chg}, "chg_310_config", "change", "无配置中心改动"),
        ok("knowledge.search", {"service": s}, "kb_deploy_check", "knowledge",
           "KB-REL-003：发布后自动检查按 30 分钟错误绝对数判定，高峰期易误报，应结合错误比例与同时段基线复核"),
    ]
    return fixture(
        "ho-p2-deploy-noise-event",
        "P2 EVENT：发布后自动检查按错误绝对数报警，实际错误比例与发布前、前 7 天同时段一致，不存在故障。合成数据。",
        alert("alt-ho-suggest-20260805-203000", "2026-08-05T20:30:00+08:00", "tenant-search", "P2", "EVENT",
              "PostDeployErrorCountHigh", "发布后错误数超过阈值", s, "GET /api/v1/suggest", chg, {"error_count": "412 / 30min"}),
        rs, required=[], root=None, caps=["metrics", "logs", "change"], skills=["event", "problem"],
        facts=[f("发布前后错误比例均约 0.4%，与前 7 天同时段一致", "met_suggest_5xx"),
               f("错误数上升来自晚高峰请求量增加，错误类型分布不变", "met_suggest_qps", "log_suggest_errors"),
               f("延迟无变化，发布只调整排序权重", "met_suggest_p99", "code_310_diff")],
        hyps=[h("hyp_release_regression", "发布 2026.08.05.1 引入回归导致错误增加", "RULED_OUT", 0.05,
                counter=["met_suggest_5xx", "log_suggest_errors"])],
        gaps=["未发现故障：建议复核发布检查规则，改用错误比例并结合同时段基线"], conf=0.2)


def main() -> int:
    for fx in (d1(), d2(), d3()):
        path = OUT / fx["meta"]["fixture_id"] / "fixture.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(fx, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
