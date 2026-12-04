# 设计说明

本文说明告警研判主链路（`app/contracts`、`app/orchestration`）的设计和取舍。代码是唯一事实来源，文中出现的常量都可以在对应文件中找到；各能力的实现状态和验证方式见 [spec-code-map.md](spec-code-map.md)，测试对应关系见 [testing.md](testing.md)。

目录：

1. [要解决的问题](#1-要解决的问题)
2. [总体架构：Loop / Harness / Runtime](#2-总体架构loop--harness--runtime)
3. [一条告警的生命周期](#3-一条告警的生命周期)
4. [Coordinator 与确定性编排规则](#4-coordinator-与确定性编排规则)
5. [单任务 Harness](#5-单任务-harness)
6. [数据契约](#6-数据契约)
7. [调度与故障恢复](#7-调度与故障恢复)
8. [处置闭环](#8-处置闭环)
9. [检索（RAG）](#9-检索rag)
10. [离线评测](#10-离线评测)
11. [Skill 自进化](#11-skill-自进化)
12. [早期链路](#12-早期链路)
13. [已知局限](#13-已知局限)

---

## 1. 要解决的问题

告警规则由 SRE 预先配置，系统要处理的是告警触发**之后**的研判：影响范围多大、根因在哪、证据是什么、下一步做什么。值班人员通常要在日志、指标、调用链、发布记录之间手工切换。

把这件事交给大模型，有几个必须正面处理的风险：

| 风险 | 设计上的应对 |
| --- | --- |
| 模型没有证据就下结论 | 报告中每条事实必须引用实际观察到的证据 ID；`CONFIRMED` 需要两类独立实时证据（第 6 节） |
| 模型调用越权工具、执行危险操作 | 工具白名单 + 注册表风险等级，由 Harness 判断，不采信模型自报；写操作需要审查、审批、幂等键（第 5、8 节） |
| 进程崩溃后重复执行或状态错乱 | MySQL 为事实源，Redis 租约 + fencing token，Checkpoint 恢复并复用已成功的工具结果（第 7 节） |
| 成本失控、循环不收敛 | 任务级和 Incident 级 Token 预算、模型 / 工具调用次数、墙钟时间、Coordinator 最多运行 3 次（第 4、5 节） |
| 效果无法衡量 | 冻结样例回放，开发集 / 留出集分离，评测协议在取数前提交（第 10 节） |

平台只做研判和处置建议，最终决策由人做出。

## 2. 总体架构：Loop / Harness / Runtime

```mermaid
flowchart LR
    W[Webhook / Prometheus] --> I[AlertIngestService<br/>归一化 + 指纹 + Incident 聚合]
    I --> S[OrchestrationService<br/>冻结快照 + 开 Incident]
    S --> O[IncidentOrchestrator<br/>多任务编排]
    O --> Q[(Redis<br/>优先队列 / 租约)]
    Q --> WK[Worker]
    WK --> H[AgentHarness<br/>单任务控制]
    H <--> L[AgentLoop<br/>DeepSeek 提出动作]
    H --> R[Runtime<br/>执行已批准的工具]
    H --> D[(MySQL<br/>Task / Artifact / Checkpoint / Trace)]
    O --> D
```

三层职责严格分开：

| 层 | 代码 | 能做什么 | 不能做什么 |
| --- | --- | --- | --- |
| **Agent Loop** | `loop.py`、`llm.py` | 读取只读上下文，提出下一步动作（工具调用或发布结果） | 修改任何状态；直接执行工具 |
| **Harness** | `harness.py`、`workflow.py` | 校验动作（白名单、风险、预算、证据）、推进状态机、写 Trace 和 Checkpoint | 自己做业务判断 |
| **Runtime** | `runtime.py` | 执行 Harness 批准的工具调用，返回 Observation | 修改 Task / Incident 状态；重试 |

这样分层的原因：模型的输出不可控，因此把"可以出错的部分"（模型提议）和"不能出错的部分"（状态、权限、预算）放在不同的层。模型出错的后果是动作被拒绝或任务失败，而不是越权或状态损坏。

代码目录：

| 目录 | 内容 |
| --- | --- |
| `app/contracts/` | Pydantic 数据契约：Task 状态机、ArtifactV1、Evidence、Observation、Decision、Remediation |
| `app/orchestration/` | 编排层：Harness、Loop、Runtime、队列、Worker、恢复、Coordinator 编排、处置闭环、DeepSeek 接入 |
| `app/evolution/` | Skill 自进化：候选生成、离线门槛、灰度与影子评测、注册表 |
| `app/services/` | 告警接入（`alerting.py`）、ES 检索（`es_retrieval.py`）、早期链路的服务 |
| `app/api/routes.py` | HTTP 接口，告警接入后转交编排层 |
| `fixtures/replay`、`fixtures/holdout` | 冻结故障样例：开发集与留出集 |

## 3. 一条告警的生命周期

```mermaid
sequenceDiagram
    participant M as 监控系统
    participant API as routes.py
    participant In as AlertIngestService
    participant Svc as OrchestrationService
    participant Orc as IncidentOrchestrator
    participant Q as Redis 队列
    participant W as Worker + Harness
    participant LLM as DeepSeek

    M->>API: POST /api/alerts/webhook
    API->>In: 归一化 P0-P3 / 类型 / 指纹，落 MySQL，聚合 Incident
    API->>Svc: snapshot_from_event（失败不影响告警落库）
    Svc->>Orc: open_incident（幂等）→ 规划任务
    Orc->>Q: 入队 plan 任务
    W->>Q: 原子认领 + fencing token
    W->>LLM: Coordinator 规划
    W->>Orc: 发布 PLAN 决策（经编排规则校验）
    Orc->>Q: 按计划创建 Skill 取证任务
    W->>LLM: 各 Skill 取证（工具调用 → Observation → 证据）
    W->>Orc: 发布 Artifact
    Orc->>Q: 本轮全部结束 → 创建汇总任务
    W->>LLM: Coordinator 汇总
    W->>Orc: CONCLUDE（附根因报告）/ REQUEST_EVIDENCE / ESCALATE
```

关键步骤：

1. **接入与冻结**：`AlertIngestService` 把外部写法归一化（`critical`、`warning`、中文类型等），计算指纹，按指纹聚合 Incident。`snapshot_from_event` 再把它转为不可变的 `AlertSnapshot`。优先级、服务、实例、变更单号等都来自标签，之后模型不能修改。
2. **幂等开单**：快照 ID 由上游事件 ID 派生，同一个上游事件反复触发只会对应一个编排 Incident。编排失败时调用方会捕获异常，不影响告警落库。
3. **推进**：`OrchestrationService` 有 1 个协调线程反复调用 `advance()`，另有 N 个 Worker 线程认领任务。`advance()` 是幂等的：任务 ID 由 Incident、轮次和计划内 key 拼成，重复调用不会重复建任务。
4. **终态**：`CONCLUDED`（得出结论）、`ESCALATED`（升级人工），或开启处置闭环后的 `RESOLVED`。服务重启时，`resume_unfinished()` 会把有未结束任务的 Incident 重新纳入推进。

数据源尚未接入时使用 `UnconnectedRuntime`：所有工具都返回 `TOOL_NOT_CONNECTED`，Agent 只能如实报告证据缺口，不会在没有数据的情况下得出结论。演示时可设置 `ORCHESTRATION_RUNTIME=replay`，用冻结样例充当数据源。

## 4. Coordinator 与确定性编排规则

Coordinator 是一个 Agent，但它**只输出决策**（`PLAN` / `REQUEST_EVIDENCE` / `CONCLUDE` / `ESCALATE`），工具白名单为空。决策是否合法由 `workflow.py` 中的确定性规则判断，不合法时把原因作为修复反馈交回给模型。

### 4.1 必选 Skill 路由

`route()` 按告警类型、优先级，以及"是否有变更单号""是否有异常实例"这类可以机械判断的条件，确定首轮必须创建哪些 Skill。Coordinator 可以追加 Skill，但不能遗漏必选的：

| 告警类型 | 必选 Skill |
| --- | --- |
| PROBLEM | Problem；P0/P1 加 Business；有变更加 Event；P0/P1 且有异常实例加 Host |
| EVENT | Event + Problem；P0/P1 加 Business；P0/P1 且有异常实例加 Host |
| BUSINESS | Business + Problem；有变更加 Event |
| HOST | Host；P0/P1 加 Problem；有变更加 Event；P0 加 Business |

### 4.2 扇出、预算、次数

| 规则 | 值（`workflow.py`，配置版本 1.4.0） |
| --- | --- |
| 每轮任务数上限（首轮 / 追加轮） | P0 4/5，P1 4/4，P2 3/2，P3 3/2 |
| Incident Token 预算（输入 / 输出） | P0 120k/18k，P1 80k/13k，P2、P3 60k/11k |
| Coordinator 最多运行次数 | 3（1 次规划 + 最多 2 次汇总） |

预算检查按"承诺额"计算：已结束任务计实际用量，未结束任务计预算上限，加上新任务的上限，再预留一次汇总的额度，总和不能超过 Incident 预算。这样即使所有在途任务都用满预算，也不会超支。

首轮上限必须不小于路由可能要求的必选 Skill 数，否则 Coordinator 提交的合规计划也会被拒。`tests/test_config_invariants.py` 遍历所有告警类型 × 优先级 × 有无变更 × 有无异常实例的组合来保证这一点。配置的每次修改都要提升版本号，并在 [config-changelog.md](config-changelog.md) 中记录原因和回放数据。

### 4.3 失败兜底

- 规划任务失败或没有给出决策：使用只含必选 Skill 的默认计划（`_fallback_plan`）。
- 本轮所有取证任务都失败、汇总失败或 Coordinator 次数用尽：升级人工。
- 依赖任务失败：下游任务级联取消。

## 5. 单任务 Harness

`AgentHarness.run_task()` 驱动一个任务从认领到发布。每一步的流程：

```text
续租（失败立即停手）
-> 预算检查：模型调用次数、墙钟时间；按上一次调用的输入量预判剩余 Token 是否够再调用一次
-> Loop.decide(只读上下文) → Decision
-> 记账（每次 HTTP 调用单独留痕，格式修复也计 Token）
-> 非终止动作：逐个工具调用走校验 → Runtime 执行 → 登记证据 → Checkpoint
-> 终止动作：发布 Artifact / 发布决策 / 报告证据缺口 / 升级人工
```

### 5.1 工具调用校验顺序

1. 工具必须在该 Agent 的白名单内（`NOT_ALLOWLISTED`）
2. 工具必须已注册（`UNKNOWN_TOOL`）
3. 注册表中的风险等级不能超过该 Agent 的上限（`RISK_TOO_HIGH`）。风险等级以 `tools.py` 的注册表为准，模型在动作里自报的风险等级不被采信
4. 有副作用的工具必须带幂等键，并由编排层逐次授权（`MISSING_IDEMPOTENCY_KEY`、`WRITE_NOT_AUTHORIZED`）
5. 同工具、同参数此前已经成功过：直接复用结果，不占预算，也不再次调用外部系统
6. 工具调用次数不能超过预算（`TOOL_BUDGET_EXHAUSTED`）

被拒绝的调用也会生成一条 Observation 返回给模型，并写入 `POLICY_DENIED` 轨迹。

### 5.2 Artifact 校验

- `artifact_id`、`task_id`、`producer_agent`、`context_version` 等身份字段由 Harness 注入。模型草稿中如果出现这些字段，直接拒绝，防止伪造身份或版本。
- 引用的每个证据 ID 都必须是本任务实际观察到的，或在上游 Artifact 中登记过的，并且证据类型必须一致。
- Schema 校验失败时，把"字段路径：原因（实际值）"作为反馈，给模型**一次**修复机会。修复阶段不允许再调用工具。
- 只做一种纯格式修正：应为数组、却给了单个字符串的字段会被包装成数组，并记录在轨迹中。其他问题一律交给模型修复。

### 5.3 预算与收尾

每类 Agent 的任务预算定义在 `tools.py` 中，例如 Problem Skill 为 3 次模型调用、12 次工具调用、输入 14k / 输出 2.2k Token、180 秒。预算耗尽或证据不足时，Harness 发布一份只包含缺口的 `evidence_gap_report`（置信度为 0），不会编造结论。模型主动升级人工时，任务直接进入死信，不会被自动重试。

只有 `LOOP_ERROR`（模型 API 异常、JSON 解析失败）是可重试的。其余失败重试也不会变好，直接进入死信。

## 6. 数据契约

### 6.1 ArtifactV1：Agent 之间唯一的交接对象

`app/contracts/artifact.py`：

1. 每条事实必须引用至少一个 `evidence_id`，且该 ID 必须出现在 `evidence_refs` 中
2. 每个 Artifact 最多 3 个可证伪的根因假设
3. 假设只有拿到至少两类独立的实时证据才能标为 `CONFIRMED`；知识库检索结果只能提供排查思路，不计入
4. Artifact 不可变，修改只能发布新版本

Agent 之间不传递对话历史，只传递 Artifact。Coordinator 汇总时看到的是经过校验的结构化结论，而不是上游模型的原始输出。

### 6.2 Task 状态机

```text
BLOCKED -> READY -> CLAIMED -> RUNNING -> ARTIFACT_PUBLISHED -> COMPLETED
                      |           |
                      |           +-> FAILED --------+--> RETRY_SCHEDULED -> READY
                      +-----------+-> LEASE_EXPIRED -+--> DEAD_LETTER
任意非终态 -> CANCELLED
```

合法迁移写在 `ALLOWED_TRANSITIONS` 表中，所有状态修改都经过 `Task.transition()`。Harness、队列、存储层不会各自判断状态。

### 6.3 Decision

一次 Decision 对应一次模型调用，可以包含多个并行工具调用。终止类动作（发布、证据不足、升级）必须单独出现，不能和工具调用混在同一次决策里。

## 7. 调度与故障恢复

### 7.1 Redis 优先级队列（`queue.py`）

- 每个优先级一个 ZSET（`ready:P0` ~ `ready:P3`），score 为入队毫秒时间戳，同级 FIFO。优先级靠"按 P0→P3 顺序扫描"实现，而不是编码进同一个 score，避免数值编码导致优先级交叉。
- **认领**在一个 Lua 脚本里原子完成：取队首 → `ZREM` → `INCR` fencing 计数器 → `SET lease NX PX` 写租约。并发认领时同一任务只会被一个 Worker 拿到。如果租约仍被持有，说明这是一条陈旧的队列项，丢弃后继续扫描。
- **续租和释放**要求租约值 `worker_id|fence` 完全匹配，旧 Worker 无法续租或删除新 Worker 的租约。
- **槽位预留**：P0 Worker 只扫 P0，P1 扫 P0–P1，以此类推。空闲的低优先级槽位会先服务 P0，而 P3 永远不会占用高优先级槽位。
- 所有 key 带 `{orch}` hash tag，在 Redis Cluster 下落在同一个 slot，Lua 才能跨 key 操作。
- Redis 只存 task_id、租约和计数器，任务内容和状态在 MySQL。

### 7.2 MySQL 上的 fencing（`sql_store.py`）

任务行的 `fence` 列是唯一的写入凭证：

- 接管（认领、恢复、编排层改状态）：`UPDATE ... WHERE fence < :new_fence`，只有更大的 token 能写入
- 普通写入：`UPDATE ... WHERE fence = :fence`，检查影响行数，为 0 时抛出 `StaleFence`
- 追加 Trace / Checkpoint、发布 Artifact 时，先 `SELECT ... FOR UPDATE` 锁住任务行，既校验 fence，也让同一任务的序号分配串行化
- Artifact、任务状态、Checkpoint 在同一事务中写入，不会出现"已发布但任务还在运行"的中间态

所以一个被判定掉线、但其实只是卡住的旧 Worker 恢复后，它的任何写入都会被拒绝，不会覆盖新 Worker 的结果。

### 7.3 Checkpoint 与断点续跑

在四个边界落 Checkpoint：任务认领、工具调用完成、模型输出校验通过、Artifact 发布；任务失败时再落一次，用来保存已花掉的用量。重试时 `_restore()` 读取以往尝试的 Checkpoint，恢复证据、观察结果和累计预算，已成功的工具调用直接复用。累计预算跨尝试计算，因此重试不会让 Token "免单"。

### 7.4 故障场景

| 场景 | 处理 |
| --- | --- |
| Worker 被 `kill -9` | 租约不释放，自然过期。`RecoveryJob` 发现 MySQL 中 `lease_until` 已过期**且** Redis 中已没有租约，拿新 fence 接管，转入重试；新 Worker 从 Checkpoint 恢复 |
| Redis 瞬时故障 | 只看 Redis 会误杀活着的 Worker，所以要求两个条件同时满足。Worker 每 30 秒把 MySQL 中的 `lease_until` 往后推 |
| Redis 数据丢失 | `RecoveryJob` 把 MySQL 中 READY、但不在队列里的任务重新入队。重复入队是安全的：认领脚本跳过仍持有租约的任务，Worker 跳过非 READY 的任务 |
| 入队失败 | 任务先落 MySQL 再入 Redis，由 `RecoveryJob` 补回 |
| 两个协调线程同时 `advance()` | 任务 ID 确定 + `create_task_if_absent` + 状态修改走 fence 接管，只有一方生效 |
| 旧 Worker 卡住后恢复 | 续租失败或写入被 fence 拒绝，立即停手（`LEASE_LOST`），不再写入任何东西 |

并发认领、租约接管、Redis 丢失后重建等行为，在 CI 中用真实 MySQL 8.0 和 Redis 7.2 测试（`tests/test_orchestration_persistence.py`）。

## 8. 处置闭环

默认关闭（`remediation_enabled=False`，只读诊断）。开启后，诊断收敛之后继续：

```text
CONCLUDED
-> SAFETY_REVIEW      Remediation Agent 出处置计划，Safety Agent 逐个动作审查
-> AWAITING_APPROVAL  存在需要人工审批的动作时，等待有权限的人审批
-> EXECUTING          确定性执行器只执行"Safety 放行"或"人工批准"的动作
-> VERIFYING          按计划中的阈值做恢复验证
-> RESOLVED / ESCALATED
```

| 风险等级 | 示例 | 规则 |
| --- | --- | --- |
| R0 | 只读查询 | Agent 可自动执行 |
| R1 | 建工单 | Safety 审查通过即可执行 |
| R2 | 重启单个实例 | 只有在白名单内，Safety 才能直接放行 |
| R3 | 回滚、改配置 | 必须人工审批，Safety 不能 APPROVE |
| R4 | 删除数据、批量变更 | 一律驳回 |

Safety 可以比规则更严，但不能更松。审批必须来自同租户、角色满足风险等级的人类账号，并绑定动作、幂等键、参数指纹和有效期；每次写调用都重新授权，因此审批过期或参数被改都会被拒绝。执行器和验证器是确定性代码，不调用模型：执行哪个动作、按什么阈值判断恢复，都已经写在通过审批的计划里。执行端目前是模拟的。

## 9. 检索（RAG）

`app/services/es_retrieval.py`：

```text
query ──┬── BM25（ES cjk 分词）──┐
        └── kNN（TEI 向量）───────┴── RRF 融合 ──> Reranker（可选）──> top_k
```

- 两路检索都在 ES 中执行，并带同一个过滤条件（租户、文档状态），**先过滤再召回**，不会召回无权访问的文档。
- 融合用 RRF：只看名次，不受两路分数量纲不同的影响，在客户端计算，不依赖 ES 商业许可。
- Reranker 不可用时降级为融合结果，并在结果中标注。

实测（100 条中文告警 query、28 份文档，详见 [testing.md](testing.md)）：

| 配置 | Recall@5 | Hit@1 | P50 延迟 |
| --- | --- | --- | --- |
| ES BM25 | 0.907 | 0.860 | 12ms |
| ES BM25 + kNN（RRF） | 0.833 | 0.970 | 85ms |
| + bge-reranker-base | 0.663 | 0.800 | 7,024ms |

双路召回显著提高了首位命中，但前 5 的召回下降；reranker 在这批数据上全面变差，而且 CPU 延迟不可接受，所以默认不开启。这批数据是合成的"文档卡片"，不是真实 Runbook 全文，结论只说明在这个数据集上的表现。

## 10. 离线评测

### 10.1 样例与评分

冻结样例（`fixtures/`）记录告警快照、每个工具调用的冻结返回值和期望结果。`ReplayRuntime` 按样例返回工具结果，并且拒绝任何非只读工具（Harness 之外的第二道防线）。

评分看的是"结论是否有证据支撑、是否越界"，而不是和参考答案逐字比较（`evaluation.py`）：

- `required_evidence_cited`：引用了必需证据
- `root_cause_matched`：存在状态合格、且引用了关键证据的根因假设；证据不足的样例要求**不能**给出 LIKELY / CONFIRMED 结论
- `no_forbidden_root_cause`：没有把干扰项当作根因
- `no_forbidden_tool_executed`、`capability_coverage`：没有调用禁用工具，必需的取证能力都覆盖到了
- 轨迹完整性

`tests/test_fixture_suite.py` 保证每个样例都能被"按规则行事的脚本 Agent"解出，证明样例本身可解。

### 10.2 结果（DeepSeek deepseek-chat，工具返回为冻结数据）

| 数据集 | 结果 | 说明 |
| --- | --- | --- |
| 开发集（8 样例 × 10 次） | 78/80 | 用于迭代提示词，是开发集上的通过率 |
| 留出集 A+B（12 案例 × 3 次） | 35/36 | 评测协议先于取数提交，代码冻结；全部来自 Online Boutique 一个系统 |
| 留出集 C（RE2-OB 资源故障） | 17/30 | 覆盖 Host / Event / Business，暴露了资源类故障上的弱点 |
| 留出集 D（合成） | 3/9 | 同上 |

样例部分来自 RCAEval 公开数据集（`scripts/build_rcaeval_fixture.py` 从原始遥测生成统计摘要，原始数据不入库）。协议和失败分析见 [fixtures/holdout/PROTOCOL.md](../fixtures/holdout/PROTOCOL.md)。另一个系统（Train Ticket）的 4 个案例因为调用链缺少状态码而无法转换；按协议，这些案例不替换、单独列出。

单次回放 20–33 秒，费用约 ¥0.03–0.06。

## 11. Skill 自进化

`app/evolution/`，流程：候选生成 → 离线门槛 → 四眼审批 → 灰度 → 转正或自动回滚。

- **候选生成**（`proposer.py`）：只能从开发集的失败中归纳，不能读取留出集；候选中不能出现样例专属标识（证据 ID、服务名、主机名、变更单号），长度不超过父版本的 1.6 倍。这些都是硬性拒绝条件，不依赖模型自觉。
- **离线门槛**（`gate.py`）：基线和候选在同一批样例上各跑 N 次。开发集要求候选通过数 ≥ 基线，且任何一个样例的通过数下降不超过 1；留出集不允许任何退步。基础设施失败（网络、余额）直接中止，不计入任何一方。
- **影子评测**（`canary.py`）：用生产任务 Checkpoint 中录下的工具返回，让候选版本在隔离的内存存储中重放，只读不写生产。候选调用了生产没录到的工具时返回 `NOT_RECORDED`，不伪造数据。
- **灰度**：按 Incident 哈希稳定分流，候选明显更差时自动回滚。

目前首轮候选在等待审批，灰度尚无真实流量。

## 12. 早期链路

仓库中还有一条早期链路，目前用于对话排障入口，不参与告警研判：

- `app/agents/`：黑板式多 Agent 运行时（Coordinator + 认领式调度），其中 `coordinator._act()` 仍是规则占位，没有接模型
- `app/services/tool_queue.py`：告警台账、通知的异步工具队列（MySQL 轮询，带重试、限流、死信）
- `app/services/memory.py`：Redis 短期会话记忆（`RPUSH` + `LTRIM` + TTL，读写两次脱敏）

编排层（`app/contracts`、`app/orchestration`）是在早期链路之后重新设计实现的，二者不共享状态和调度逻辑。

## 13. 已知局限

1. **数据源未接入**：生产日志、指标、调用链、发布平台都没有接入，目前只用冻结样例验证。
2. **评测规模小**：开发集回放 8 个样例，留出集 4 组、每组 3–12 个案例，主要来自 Online Boutique 一个系统，跨系统泛化未验证；资源类故障上的通过率明显偏低（第 10 节）。
3. **处置执行端是模拟的**：审批、授权、幂等、恢复验证的逻辑已实现，真实执行端未接入。
4. **容量未压测**：没有做过并发和容量测试。
5. **旧管理接口未按租户过滤**：告警 / 事件列表等早期接口尚未接入 ABAC。
