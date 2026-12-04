# 设计规格与当前代码对照

核对日期：2026-11-24（上一版 2026-09-25）。来源：项目设计规格文档《告警助手代码级文档》（未随仓库公开，下表“文档章节”指该文档的章节号）。
本文件记录本地源码核查结果。“已实现”指代码与自动化测试存在；“已验证”另注明验证方式（单元测试、CI 中的真实 MySQL/Redis、真实模型回放）。
不代表文档里的生产容量、真实数据源接入或模型效果目标已经达成。

## 架构边界

新编排层（`app/contracts`、`app/orchestration`）按规格实现：Agent Loop 提出动作，Harness 控制流程、预算、权限和状态，Runtime 执行已批准动作并返回 Observation。
旧链路（`app/agents/*`、`EventDrivenAgentRuntimeService`、对话 Harness）仍在，用于对话排障；告警接入在开启 `ORCHESTRATION_ENABLED` 后同时交给新编排层。

```mermaid
flowchart LR
    W[Webhook / Prometheus] --> I[AlertIngestService 落库聚合]
    I --> S[OrchestrationService：快照 + Incident]
    S --> H[Harness：流程/预算/权限/状态]
    H --> L[Agent Loop：DeepSeek 提出动作]
    L --> H
    H --> R[Runtime：只读取证 / 已审批动作]
    R --> O[Observation + Evidence]
    O --> H
    H --> D[(MySQL：Task/Artifact/Checkpoint/Trace)]
    H --> Q[(Redis：优先队列/租约)]
```

## 实现对照

| 文档章节/能力 | 当前入口 | 状态 | 验证与剩余缺口 |
| --- | --- | --- | --- |
| 0 全局配置与版本 | `app/orchestration/workflow.py`（`ORCHESTRATION_CONFIG_VERSION`）、`docs/config-changelog.md` | 已实现 | 配置变更都有版本、原因和回放数据；`tests/test_config_invariants.py` 检查首轮上限与 Incident 预算自洽 |
| 2 告警模型与 P0-P3 | `app/services/alerting.py`、`app/orchestration/service.py` | 已实现 | 接入层归一化后冻结为 `AlertSnapshot`；快照字段来自标签，模型不能修改优先级 |
| 3 模型与预算 | `app/orchestration/llm.py`、`harness.py` | 已实现、已验证 | DeepSeek 接入；任务级与 Incident 级 Token 预算、调用前预判、逐次调用留痕；真实回放验证 |
| 5-7 Loop / Harness / Runtime | `app/orchestration/loop.py`、`harness.py`、`runtime.py` | 已实现、已验证 | Schema、证据引用、工具白名单、预算校验；只读回放 Runtime、未接入数据源时 `UnconnectedRuntime` 不伪造证据 |
| 8 黑板、Claim、Checkpoint | `store.py`、`sql_store.py`、`queue.py`、`worker.py`、`recovery.py` | 已实现 | fencing token、原子认领、心跳、断点恢复与工具结果复用；真实 MySQL / Redis 部分只在 CI 中运行 |
| 9 专家 Agent / 13 四类 Skill | `tools.py`、`prompts.py`、`workflow.py` | 已实现、已验证 | Coordinator（规划 / 汇总 / 追加取证）+ Problem / Event / Business / Host + Code Analysis；见下方回放结果 |
| 10 上下文 | `llm.py`（`artifact_summary`） | 已实现 | 摘要交接保留全部证据 ID、假设状态、反证和缺口 |
| 12 RAG | `app/services/es_retrieval.py`、`knowledge.py` | 已实现、本地容器验证 | ES BM25（cjk）+ kNN 双路召回、RRF 融合、TEI Reranker、按租户先过滤再召回。实测（`docs/testing.md`）：双路把 Hit@1 从 0.86 提到 0.97，但 Recall@5 从 0.91 降到 0.83；bge-reranker-base 在该评测上全面变差且 CPU 延迟约 7 秒，默认不开启。文档的 Qwen Reranker 未部署评测 |
| 13.8 Skill 自进化 | `app/evolution/*`、`scripts/evolve_skill.py`、`skills/evolution/registry.json` | 已实现，首轮候选待审批 | 候选生成（防过拟合检查）→ 开发集 / 留出集门槛 → 四眼审批 → 灰度（哈希路由）→ 转正 / 自动回滚；影子评测重放生产任务的录制工具结果；灰度尚无真实流量 |
| 14 MCP / 工具白名单 | `tools.py`（注册表与 Profile）、`app/mcp_tools/server.py` | 部分 | 编排层工具白名单、风险等级以注册表为准；生产日志 / 指标 / 调用链数据源未接入（只有冻结样例回放） |
| 15 队列 | `queue.py`（Redis ZSET + Lua） | 已实现 | 逐级取队列、同级 FIFO、预留槽位；旧 `tool_queue.py` 仍服务于旧链路 |
| 16 数据 | `sql_store.py`、`app/models/entities.py` | 已实现 | Incident / Task / Artifact / Checkpoint / Trace / Decision / Approval 表；旧表新增列通过 `bootstrap._add_missing_columns` 补齐 |
| 17 权限 RBAC + ABAC | `app/core/access.py`、`remediation_flow.py`、`app/api/routes.py` | 已实现 | 角色权限 + 租户 / 环境 / 服务属性，默认拒绝；通配符只对平台管理员生效、管理员不审批；越权访问 Incident 返回 404；审批再由编排层按风险等级二次校验；旧管理接口（告警 / 事件列表）尚未按租户过滤 |
| 18 报告 | `harness.py`、`evaluation.py` | 已实现 | 报告中的事实必须引用已登记证据，CONFIRMED 需两类独立证据；冲突证据保留 |
| 19/21 数据与评测 | `fixtures/replay`（开发集 8）、`fixtures/holdout`（留出集 12）、`scripts/run_llm_replay.py` | 已实现、已验证 | 文档目标 100 条金标未达成；当前 20 个冻结样例，其中 16 个来自 RCAEval 公开数据集 |
| 22 处置闭环 | `remediation.py`、`remediation_flow.py` | 已实现（执行端模拟） | R3 必须人工审批、审批一次性且绑定状态、幂等防重复执行、恢复验证；真实执行端未接入 |
| 28 部署 | `Dockerfile`、`docker-compose.yml` | 部分 | 未验证文档的 4 核 8G 容量或 70–80 人并发 |

## 真实模型回放结果（DeepSeek deepseek-chat，工具返回为冻结数据）

| 数据集 | 结果 | 说明 |
| --- | --- | --- |
| 开发集（8 样例 × 10 次） | 78/80 通过全部检查，根因检查 80/80 | 用于迭代提示词，是开发集上的通过率 |
| 留出集（12 案例 × 3 次） | 35/36 | 取数前提交协议、代码冻结；全部来自 Online Boutique 一个系统 |
| 端到端 Webhook | 告警 → CONCLUDED 约 30 秒 | SQLite + 内存队列 + 回放数据源 |

## 规格自身需要统一的条目

按文档第 0 章“单一约束来源”执行实现决策：

1. Coordinator 是否能执行工具：已统一为 Coordinator 只输出决策，工具白名单为空（`COORDINATOR.allowed_tools`）。
2. 重排模型 4B / 0.6B：本地验证用 bge-reranker-base（CPU 可运行），模型地址可配置；不报告文档模型的效果数字。
3. Skill 命名：编排层使用 `problem-alert-skill@x.y.z` 形式的版本号，自进化注册表按该版本号管理；旧 `skills/` 目录的 Registry 未改动。
4. R2 审批：已统一为 Safety 只能放行白名单内的 R2（`R2_SAFETY_ALLOWLIST`），其余 R2 / R3 人工审批，R4 一律拒绝。
5. 优先级队列：已实现为逐级取队列、同级按到达时间排序，并有并发不重复认领测试。

## 剩余缺口

1. 生产数据源适配（日志、指标、调用链、发布、代码平台）：目前只有冻结样例回放与 `UnconnectedRuntime`。
2. 金标规模：20 个冻结样例，距离文档的 100 条人工审核金标仍有差距；跨系统泛化（Train Ticket）未验证。
3. 自进化灰度与影子需要真实流量才能产出有效数据；留出集只覆盖 Problem Skill，Host 等 Skill 的留出门槛目前为“不适用”。
4. 旧管理接口的租户过滤、容量与并发测试。
