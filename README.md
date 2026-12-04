# EvoHarnessAlert 运维告警 Agent 平台

多 Agent 告警根因分析平台。Prometheus / Webhook 告警接入后，由 Coordinator 规划任务，Problem / Event / Business / Host / Code Analysis 专家 Agent 调用日志、指标、调用链和变更工具取证，最终输出带证据引用的根因报告。平台只做研判和处置建议，不替代值班人员决策。

## 架构

```mermaid
flowchart LR
    W[Webhook / Prometheus] --> I[告警接入：归一化 + Incident 聚合]
    I --> S[OrchestrationService]
    S --> H[Harness：流程 / 预算 / 权限 / 状态]
    H --> L[Agent Loop：DeepSeek 提出动作]
    L --> H
    H --> R[Runtime：执行已批准的动作]
    R --> O[Observation + Evidence]
    O --> H
    H --> D[(MySQL：Task / Checkpoint / Trace)]
    H --> Q[(Redis：优先队列 / 租约)]
```

## 核心能力

- **分层编排**：Agent Loop 只提出动作，Harness 逐步校验 Schema、证据引用、工具白名单和 Token 预算，Runtime 只执行已批准的动作。代码在 `app/contracts`、`app/orchestration`。
- **断点续跑**：任务状态和 Checkpoint 落 MySQL，Redis 优先队列 + 租约 + fencing token 防止重复认领，进程崩溃后从断点恢复并复用已成功的工具结果。
- **RAG 混合检索**：Elasticsearch BM25 + kNN 双路召回、RRF 融合，按租户先过滤再召回。
- **离线评测**：基于冻结故障样例（含 RCAEval 公开数据集）做真实模型回放，开发集与留出集分离，评测协议在取数前提交。
- **Skill 自进化**：候选生成 → 开发集 / 留出集门槛 → 人工审批 → 灰度 → 自动回滚。
- **处置闭环**：动作按风险分级，高风险动作必须人工审批，执行前后做幂等和恢复验证。

## 当前边界

- 生产日志、指标、调用链数据源尚未接入，目前用冻结样例回放验证。
- 处置闭环的执行端为模拟；群机器人通知、自动修复 PR 尚未实现。

各项能力的实现状态、验证方式和评测结果见 [规格与代码对照](docs/spec-code-map.md)。

## 快速开始

```bash
pip install -r requirements.txt      # Python 3.11+
python -m pytest -q                  # 默认 mock 模型；未配置 MySQL / Redis 的集成测试会自动跳过

docker compose up -d                 # MySQL + Redis + 应用，控制台 http://127.0.0.1:8080

# 真实模型回放：需要在 .env 中配置 DEEPSEEK_API_KEY（会产生调用费用）
python scripts/run_llm_replay.py --fixture fixtures/replay/p1-payment-callback-dependency --runs 1
```

告警接入时启用编排层：在 `.env` 中设置 `ORCHESTRATION_ENABLED=true`；演示时可加 `ORCHESTRATION_RUNTIME=replay`，用冻结样例充当数据源。配置项说明见 `.env.example`。

## 代码导读

| 想看什么 | 从这里开始 |
| --- | --- |
| 单个 Agent 任务如何被控制（白名单、预算、证据校验、Checkpoint 恢复） | `app/orchestration/harness.py` |
| 多 Agent 编排（必选 Skill 路由、扇出上限、Incident 预算、兜底与升级） | `app/orchestration/workflow.py` |
| Redis 优先队列与租约（Lua 原子认领、fencing token） | `app/orchestration/queue.py`、`worker.py`、`recovery.py` |
| MySQL 上的 fence 校验与原子发布 | `app/orchestration/sql_store.py` |
| Agent 之间的交接契约与任务状态机 | `app/contracts/artifact.py`、`app/contracts/task.py` |
| ES 混合检索 | `app/services/es_retrieval.py` |
| 回放评测 | `app/orchestration/evaluation.py`、`scripts/run_llm_replay.py`、`fixtures/` |

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/design.md](docs/design.md) | 设计说明：分层架构、编排规则、调度与故障恢复、评测 |
| [docs/spec-code-map.md](docs/spec-code-map.md) | 设计规格与代码对照、真实模型回放结果、剩余缺口 |
| [docs/testing.md](docs/testing.md) | 功能点与测试对应关系、运行方式 |
| [docs/config-changelog.md](docs/config-changelog.md) | 编排配置版本与变更原因 |
| [docs/frontend-dataset.md](docs/frontend-dataset.md) | 中文控制台与回放数据集 |
| [docs/local-integration.md](docs/local-integration.md) | 本地 MySQL / Redis 联调记录 |
