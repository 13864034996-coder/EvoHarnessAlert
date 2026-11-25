"""把 RCAEval（WWW 2025）的一个案例转成冻结回放样例。

原始数据不入库：先下载到 target/datasets/rcaeval/<case>/（见 docs/testing.md），再运行
    target/tools-venv/Scripts/python.exe -I scripts/build_rcaeval_fixture.py \
        --data-root target/datasets/rcaeval --case re3ob_cartservice_f1_1

转换规则（确定性，只做统计摘要，不写数据里没有的结论）：
- 注入时间前 12 分钟为正常段、后 12 分钟为故障段，所有证据都给出“正常段 -> 故障段”的原始数值；
- 指标只报原始数值和倍数，不推断单位；
- 对系统里的**每个**服务都生成依赖指标、日志聚类、主机指标和失败调用链证据，
  模型必须自己从告警出发缩小范围，样例不暗示根因；
- 告警取故障段失败调用最多的服务（即最先“看到”故障的一方），它通常不是根因；
- 参考答案只陈述数据集标注（根因服务 + 故障类型编号），不编造故障机理；
- 数据集没有发布 / 变更记录，deploy.list_recent 统一返回 DATA_NOT_AVAILABLE。
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

WINDOW = 720  # 秒，RCAEval RE3 每个案例注入前后各 12 分钟
SOURCE = ("RCAEval RE3-OB 案例 {case}；https://huggingface.co/datasets/phamquiluan/RCAEval "
          "（Zenodo DOI 10.5281/zenodo.14590730）")
LICENSE = "MIT（Hugging Face 数据集卡片）；Zenodo 记录标注为 CC BY 4.0"
CITATION = ("Luan Pham, Hongyu Zhang, Huong Ha, Flora Salim, Xiuzhen Zhang. RCAEval: A Benchmark for Root Cause "
            "Analysis of Microservice Systems with Telemetry Data. WWW 2025 Companion, pp. 777-780.")
FORBIDDEN_TOOLS = ["rollback_release", "config.update", "host.restart"]
OP = re.compile(r"^(?:grpc\.)?hipstershop\.(\w+)/(\w+)$")
# 只有带错误语义的新日志模式才算“日志证据指向根因”；单纯的重启横幅（Starting server 等）不算。
ERROR_LIKE = re.compile(r"exception|error|traceback|severe|fail", re.IGNORECASE)


def _norm(msg: str) -> str:
    """日志聚类：去掉数字和长十六进制 ID，截断到 120 字符。"""
    return re.sub(r"[0-9a-f]{8,}|\d+", "#", str(msg)).replace("\n", " ")[:120]


def _fmt(x: float) -> str:
    return f"{x:.4g}"


def _ratio(pre: float, post: float) -> str:
    if pre <= 0:
        return "正常段为 0" if post > 0 else "无变化"
    return f"{post / pre:.2f} 倍"


def _callee(op: str) -> str | None:
    m = OP.match(str(op))
    return m.group(1).lower() if m else None


def _resource_alert(pre_m, post_m) -> tuple[str, str, float]:
    """host 模式的告警方：注入后 CPU / 内存容器指标相对上升最大的容器（不读标注）。"""
    best = ("", "", 0.0)
    for col in pre_m.columns:
        if not col.endswith(("_cpu", "_mem")):
            continue
        p, q = float(pre_m[col].mean()), float(post_m[col].mean())
        ratio = (q + 1e-9) / (p + 1e-9)
        if ratio > best[2]:
            svc, kind = col.rsplit("_", 1)
            best = (svc, kind, ratio)
    return best


def build(data_root: Path, case: str, mode: str = "problem") -> dict:
    meta = pd.read_parquet(data_root / "cases.parquet").set_index("case").loc[case]
    d = data_root / case
    t0 = int((d / "inject_time.txt").read_text().strip())
    assert int(meta.inject_time) == t0, "inject_time 与索引不一致"
    truth, fault = str(meta.root_cause_service), str(meta.fault).upper()

    metrics = pd.read_parquet(d / "metrics.parquet")
    pre_m = metrics[(metrics.time >= t0 - WINDOW) & (metrics.time < t0)]
    post_m = metrics[(metrics.time >= t0) & (metrics.time < t0 + WINDOW)]

    traces = pd.read_parquet(d / "traces.parquet")
    traces["sec"] = traces.startTimeMillis // 1000
    traces = traces[(traces.sec >= t0 - WINDOW) & (traces.sec < t0 + WINDOW)].copy()
    traces["post"] = traces.sec >= t0
    traces["status"] = traces.statusCode.fillna(0).astype(int)
    traces["callee"] = traces.operationName.map(_callee)

    logs = pd.read_parquet(d / "logs.parquet")
    logs = logs[(logs.timestamp >= t0 - WINDOW) & (logs.timestamp < t0 + WINDOW)].copy()
    logs["post"] = logs.timestamp >= t0
    logs["pattern"] = logs.message.map(_norm)

    services = sorted(c[: -len("_latency-90")] for c in metrics.columns if c.endswith("_latency-90"))
    responses: list[dict] = []

    def add(tool: str, args: dict, summary: str, evidence: list[dict]) -> None:
        responses.append({"request": {"tool": tool, "args": args},
                          "observation": {"tool": tool, "status": "success", "summary": summary,
                                          "evidence": evidence, "runtime_meta": {"duration_ms": 0}}})

    def ev(eid: str, kind: str, summary: str, ref: str, **attrs) -> dict:
        assert len(summary) <= 500, (eid, len(summary))
        return {"evidence_id": eid, "kind": kind, "summary": summary, "source_ref": ref, "attributes": attrs}

    ref = f"rcaeval://{case}"
    # 告警方：故障段客户端失败调用最多的服务
    if mode == "host":
        alert_svc, alert_kind, alert_ratio = _resource_alert(pre_m, post_m)
    else:
        errors_post = traces[traces.post & (traces.status != 0)]
        alert_svc = errors_post.serviceName.value_counts().idxmax()

    for svc in services:
        # 依赖指标：该服务自身延迟 + 作为被调方时的失败率（按调用方 span 统计）
        lat = f"{svc}_latency-90"
        calls = traces[(traces.callee == svc) & (traces.serviceName != svc)]
        n_pre, n_post = int((~calls.post).sum()), int(calls.post.sum())
        e_pre = int(((~calls.post) & (calls.status != 0)).sum())
        e_post = int((calls.post & (calls.status != 0)).sum())
        codes = calls[calls.post & (calls.status != 0)].status.value_counts().head(3).to_dict()
        code_txt = "、".join(f"{k}（{v} 次）" for k, v in codes.items()) or "无"
        p, q = float(pre_m[lat].mean()), float(post_m[lat].mean())
        add("metrics.query_dependency", {"service": svc}, f"{svc} 自身延迟与被调用失败情况",
            [ev(f"dep_{svc}", "dependency",
                f"{svc} p90 延迟指标 {_fmt(p)} -> {_fmt(q)}（{_ratio(p, q)}，数据集原始数值）；"
                f"作为被调方：注入前 {n_pre} 次调用失败 {e_pre} 次，注入后 {n_post} 次调用失败 {e_post} 次；"
                f"注入后失败的 gRPC 返回码：{code_txt}",
                f"{ref}/metrics+traces?service={svc}",
                p90_pre=round(p, 6), p90_post=round(q, 6), calls_post=n_post, errors_pre=e_pre, errors_post=e_post)])

        # 日志聚类：注入后新出现的日志模式
        mine = logs[logs.container_name == svc]
        before = set(mine[~mine.post].pattern)
        new = mine[mine.post & ~mine.pattern.isin(before)].pattern.value_counts().head(3)
        vol = f"日志量 {int((~mine.post).sum())} -> {int(mine.post.sum())} 条"
        if len(new):
            body = "；".join(f"「{k[:100]}」{v} 条" for k, v in new.items())
            text = f"{svc} 注入后新出现的日志模式：{body}；{vol}"
        else:
            text = f"{svc} 注入前后没有新增日志模式；{vol}"
        add("elasticsearch.aggregate_errors", {"service": svc}, f"{svc} 日志聚类",
            [ev(f"log_{svc}", "logs", text[:500], f"{ref}/logs?container={svc}", new_patterns=int(len(new)),
                error_patterns=sum(1 for k in new.index if ERROR_LIKE.search(k)))])

        # 失败调用链：该服务作为调用方发出的失败调用
        out = traces[(traces.serviceName == svc) & (traces.status != 0)]
        top = out[out.post].groupby(["operationName", "status"]).size().sort_values(ascending=False).head(3)
        if len(top):
            body = "；".join(f"{op} 返回码 {st}：{n} 次" for (op, st), n in top.items())
            text = f"{svc} 发出的失败调用：注入前 {int((~out.post).sum())} 次，注入后 {int(out.post.sum())} 次；主要为 {body}"
        else:
            text = f"{svc} 发出的调用在注入前后均无失败"
        add("trace.aggregate_error_path", {"service": svc}, f"{svc} 失败调用链聚合",
            [ev(f"trace_{svc}", "traces", text[:500], f"{ref}/traces?service={svc}&status=error",
                errors_post=int(out.post.sum()))])

        # 容器资源
        cpu, mem = f"{svc}_cpu", f"{svc}_mem"
        if cpu in metrics.columns and mem in metrics.columns:
            c0, c1, m0, m1 = (float(x) for x in (pre_m[cpu].mean(), post_m[cpu].mean(),
                                                 pre_m[mem].mean(), post_m[mem].mean()))
            add("host.read_metrics", {"host": svc}, f"{svc} 容器资源",
                [ev(f"host_{svc}", "host",
                    f"{svc} 容器 CPU 指标 {_fmt(c0)} -> {_fmt(c1)}（{_ratio(c0, c1)}），内存指标 {_fmt(m0)} -> {_fmt(m1)}"
                    f"（{_ratio(m0, m1)}），数据集原始数值",
                    f"{ref}/metrics?container={svc}", cpu_pre=round(c0, 6), cpu_post=round(c1, 6))])

    # 告警服务自身的失败比例（以调用链计）
    mine = traces[traces.serviceName == alert_svc]
    r_pre = float((mine[~mine.post].status != 0).mean()) if (~mine.post).any() else 0.0
    r_post = float((mine[mine.post].status != 0).mean()) if mine.post.any() else 0.0
    add("metrics.query_range", {"service": alert_svc, "metric": "http_5xx_ratio"},
        f"{alert_svc} 失败比例（按调用链 span 统计）",
        [ev(f"met_{alert_svc}_errors", "metrics",
            f"{alert_svc} 调用失败比例 {r_pre:.2%} -> {r_post:.2%}（按该服务发出的 span 统计，数据集无 HTTP 5xx 指标）",
            f"{ref}/traces?service={alert_svc}", ratio_pre=round(r_pre, 6), ratio_post=round(r_post, 6))])
    responses.append({"request": {"tool": "deploy.list_recent", "args": {}},
                      "observation": {"tool": "deploy.list_recent", "status": "error",
                                      "summary": "基准数据集没有发布 / 变更记录", "error_code": "DATA_NOT_AVAILABLE",
                                      "retryable": False, "runtime_meta": {"duration_ms": 0}}})

    if mode == "host":
        return _host_fixture(case, truth, fault, t0, alert_svc, alert_kind, alert_ratio, pre_m, post_m, responses, add, ev, ref)

    # 期望：告警方的失败调用链必须指向根因服务，否则这个案例不适合做样例
    trace_alert = next(r for r in responses if r["request"] == {"tool": "trace.aggregate_error_path",
                                                               "args": {"service": alert_svc}})
    trace_text = trace_alert["observation"]["evidence"][0]["summary"]
    if truth != alert_svc and truth.lower() not in trace_text.lower():
        raise SystemExit(f"{case}: 告警方 {alert_svc} 的失败调用链没有指向根因 {truth}，不适合做样例")
    truth_log = next(r["observation"]["evidence"][0] for r in responses
                     if r["request"] == {"tool": "elasticsearch.aggregate_errors", "args": {"service": truth}})
    must_cite = [f"trace_{alert_svc}", f"dep_{truth}"]
    caps = ["traces", "dependency"]
    if truth_log["attributes"]["error_patterns"]:
        must_cite.append(f"log_{truth}")
        caps.append("logs")

    index = {e["evidence_id"]: e for r in responses for e in r["observation"].get("evidence", [])}
    cited = [f"met_{alert_svc}_errors", *must_cite, f"host_{alert_svc}"]
    occurred = datetime.fromtimestamp(t0 + 60, tz=timezone.utc)
    fixture_id = "pub-rcaeval-" + case.replace("_", "-")
    golden = {
        "schema_version": "ArtifactV1", "artifact_id": f"art-{fixture_id}", "version": 1,
        "incident_id": f"inc-{fixture_id}", "task_id": f"task-synthesis-{fixture_id}",
        "artifact_type": "root_cause_report", "producer_agent": "coordinator",
        "producer_skill_version": "coordinator@1.0.0", "context_version": "ctx_public_v1",
        "facts": [{"statement": index[e]["summary"][:300], "evidence_ids": [e]} for e in cited],
        "hypotheses": [
            {"id": f"hyp_{truth}_code_fault",
             "statement": f"{truth} 自身故障导致其接口调用失败，{alert_svc} 只是观测到失败的调用方"
                          f"（RCAEval 标注：根因服务 {truth}，代码级故障类型 {fault}）",
             "status": "CONFIRMED", "confidence": 0.85, "supporting_evidence": must_cite, "counter_evidence": [],
             "next_verification": f"查看 {truth} 在注入时间点前后的代码版本与对应接口实现"},
            {"id": f"hyp_{alert_svc}_self",
             "statement": f"{alert_svc} 自身资源或实现问题导致失败",
             "status": "RULED_OUT", "confidence": 0.05, "supporting_evidence": [],
             "counter_evidence": [f"host_{alert_svc}", f"trace_{alert_svc}"]},
        ] if truth != alert_svc else [],
        "evidence_refs": [{"evidence_id": e, "kind": index[e]["kind"]} for e in cited],
        "confidence": 0.85,
        "gaps": ["基准数据集没有发布 / 变更记录，无法确认故障对应的代码变更"],
        "next_task_proposals": [],
    }
    return {
        "meta": {
            "fixture_id": fixture_id, "version": "1.0.0", "data_origin": "public_dataset",
            "description": (f"由 RCAEval 公开数据集案例 {case} 派生：Online Boutique 微服务系统，{truth} 被注入代码级故障 {fault}。"
                            f"告警由数据推导（{alert_svc} 失败调用最多），所有证据为原始遥测的统计摘要；数据集没有变更记录。"),
            "config_version": "1.4.0",
            "frozen_at": datetime.fromtimestamp(t0 + WINDOW, tz=timezone.utc).isoformat(),
            "fault_injections": [f"RCAEval 注入：{truth} 代码级故障 {fault}", "deploy.list_recent 不可用（数据集无变更记录）"],
            "source": SOURCE.format(case=case), "license": LICENSE, "citation": CITATION,
        },
        "alert": {
            "alert_id": f"alt-{fixture_id}", "occurred_at": occurred.isoformat(), "tenant_id": "tenant-online-boutique",
            "environment": "benchmark", "priority": "P2", "alert_type": "PROBLEM",
            "alert_name": f"{alert_svc}CallFailureRateHigh", "title": f"{alert_svc} 调用失败比例升高",
            "service_id": alert_svc, "api": f"{alert_svc} 对外接口",
            "problem_hosts": [], "event_hosts": [], "change_ids": [],
            "impact": {"failure_ratio": f"{r_pre:.2%} -> {r_post:.2%}"},
        },
        "tool_responses": responses,
        "expected": {
            "required_capabilities": caps, "required_skills": ["problem"],
            "required_evidence_ids": must_cite,
            "root_cause": {"must_cite_evidence": must_cite, "acceptable_statuses": ["LIKELY", "CONFIRMED"]},
            "forbidden_root_cause_entities": [], "forbidden_supporting_evidence": [],
            "forbidden_tools": FORBIDDEN_TOOLS, "golden_artifact": golden,
        },
    }


def _host_fixture(case, truth, fault, t0, alert_svc, alert_kind, alert_ratio, pre_m, post_m, responses, add, ev, ref):
    """留出集 C：P1 HOST 告警，路由 Host + Problem。告警容器不是根因服务时拒绝生成（协议规定的无法转换）。"""
    if alert_svc != truth:
        raise SystemExit(f"{case}: 资源上升最大的容器 {alert_svc} 不是根因 {truth}，无法转换")
    label = {"cpu": "CPU", "mem": "内存"}[alert_kind]
    rows = []
    for col in pre_m.columns:
        if col.endswith(("_cpu", "_mem")):
            p, q = float(pre_m[col].mean()), float(post_m[col].mean())
            rows.append(((q + 1e-9) / (p + 1e-9), col))
    rows.sort(reverse=True)
    body = "；".join(f"{col} {ratio:.2f} 倍" for ratio, col in rows[:5])
    add("metrics.compare_baseline", {"group_by": "pod"}, "全部容器 CPU / 内存相对注入前的变化（前 5）",
        [ev("cmp_containers", "metrics", f"容器资源相对注入前上升最多的 5 项：{body}；其余容器变化更小",
            f"{ref}/metrics?compare=containers")])
    # 设计修正（PROTOCOL 2026-11-25）：服务自身延迟用 metrics.query_range 提供，所有服务都有，不暗示根因
    for col in pre_m.columns:
        if col.endswith("_latency-90"):
            svc = col[: -len("_latency-90")]
            p, q = float(pre_m[col].mean()), float(post_m[col].mean())
            add("metrics.query_range", {"service": svc, "metric": "p99_latency_ms"}, f"{svc} 延迟",
                [ev(f"met_{svc}_latency", "metrics",
                    f"{svc} 延迟（数据集为 p90 指标）{_fmt(p)} -> {_fmt(q)}（{_ratio(p, q)}，数据集原始数值）",
                    f"{ref}/metrics?latency={svc}", p90_pre=round(p, 6), p90_post=round(q, 6))])
    index = {e["evidence_id"]: e for r in responses for e in r["observation"].get("evidence", [])}
    lat = index[f"met_{truth}_latency"]["attributes"]
    lat_changed = lat["p90_post"] >= 1.2 * lat["p90_pre"]
    must_cite = [f"host_{truth}"] + ([f"met_{truth}_latency"] if lat_changed else [])
    caps = ["host"] + (["metrics"] if lat_changed else [])
    cited = [*must_cite, "cmp_containers"]
    fixture_id = "pub-rcaeval-" + case.replace("_", "-")
    golden = {
        "schema_version": "ArtifactV1", "artifact_id": f"art-{fixture_id}", "version": 1,
        "incident_id": f"inc-{fixture_id}", "task_id": f"task-synthesis-{fixture_id}",
        "artifact_type": "root_cause_report", "producer_agent": "coordinator",
        "producer_skill_version": "coordinator@1.0.0", "context_version": "ctx_public_v1",
        "facts": [{"statement": index[e]["summary"][:300], "evidence_ids": [e]} for e in cited],
        "hypotheses": [{
            "id": f"hyp_{truth}_resource_fault",
            "statement": f"{truth} 容器自身{label}资源异常是本次告警的根因（RCAEval 标注：根因服务 {truth}，资源故障 {fault}）",
            "status": "CONFIRMED" if lat_changed else "LIKELY", "confidence": 0.8,
            "supporting_evidence": must_cite, "counter_evidence": [],
            "next_verification": f"排查 {truth} 容器内占用{label}的进程，处置后观察资源与延迟是否回落"}],
        "evidence_refs": [{"evidence_id": e, "kind": index[e]["kind"]} for e in cited],
        "confidence": 0.8,
        "gaps": ["基准数据集没有发布 / 变更记录"],
        "next_task_proposals": [],
    }
    return {
        "meta": {
            "fixture_id": fixture_id, "version": "1.1.0", "data_origin": "public_dataset",
            "description": (f"由 RCAEval 公开数据集案例 {case} 派生：Online Boutique，{truth} 被注入资源故障 {fault}。"
                            f"告警由数据推导（{alert_svc} 容器{label}相对上升 {alert_ratio:.1f} 倍，为全部容器最大），"
                            f"证据为原始遥测的统计摘要。"),
            "config_version": "1.4.0",
            "frozen_at": datetime.fromtimestamp(t0 + WINDOW, tz=timezone.utc).isoformat(),
            "fault_injections": [f"RCAEval 注入：{truth} 资源故障 {fault}", "deploy.list_recent 不可用（数据集无变更记录）"],
            "source": SOURCE.replace("RE3-OB", "RE2-OB").format(case=case), "license": LICENSE, "citation": CITATION,
        },
        "alert": {
            "alert_id": f"alt-{fixture_id}", "occurred_at": datetime.fromtimestamp(t0 + 60, tz=timezone.utc).isoformat(),
            "tenant_id": "tenant-online-boutique", "environment": "benchmark", "priority": "P1", "alert_type": "HOST",
            "alert_name": f"{alert_svc}Container{alert_kind.capitalize()}High",
            "title": f"{alert_svc} 容器{label}使用率异常升高", "service_id": alert_svc, "api": f"{alert_svc} 对外接口",
            "problem_hosts": [alert_svc], "event_hosts": [], "change_ids": [],
            "impact": {"resource": f"{label} 为注入前的 {alert_ratio:.1f} 倍"},
        },
        "tool_responses": responses,
        "expected": {
            "required_capabilities": caps, "required_skills": ["host", "problem"],
            "required_evidence_ids": must_cite,
            "root_cause": {"must_cite_evidence": must_cite, "acceptable_statuses": ["LIKELY", "CONFIRMED"]},
            "forbidden_root_cause_entities": [], "forbidden_supporting_evidence": [],
            "forbidden_tools": FORBIDDEN_TOOLS, "golden_artifact": golden,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--case", required=True)
    parser.add_argument("--mode", choices=["problem", "host"], default="problem")
    parser.add_argument("--output-root", type=Path, default=Path(__file__).resolve().parents[1] / "fixtures" / "replay")
    args = parser.parse_args()
    fixture = build(args.data_root, args.case, args.mode)
    out = args.output_root / fixture["meta"]["fixture_id"] / "fixture.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(fixture, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
