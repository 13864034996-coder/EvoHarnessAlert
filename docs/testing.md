# 功能点与单元测试

## 当前结果（2026-12-04）

在项目虚拟环境（Python 3.12，与 CI 一致）执行 `.venv/Scripts/python.exe -m pytest -q`：**604 passed、32 skipped**（只含仓库中已提交的测试）。
系统自带的 Python 3.9 无法收集测试（类型注解语法），必须用 `.venv`。

32 个跳过全部是需要真实服务的集成测试：未设置 `TEST_DATABASE_URL`（MySQL）或 `TEST_REDIS_URL`（Redis）时跳过，
CI（`.github/workflows/test.yml`）会启动 MySQL 8.0 和 Redis 7.2 运行它们。本地结果**不能**证明 MySQL 事务、
Redis 原子认领和租约在真实服务上成立；这部分以 CI 结果为准。

测试数量不是代码覆盖率，也不是模型效果指标。模型效果见下文“真实模型回放”。

历史记录：2026-11-25 为 570 passed、32 skipped；2026-09-25 为 114 passed、3 skipped；增加 `tests/test_replay_dataset.py` 后为 215 passed、3 skipped。

## 新编排层（app/contracts、app/orchestration）

| 功能点 | 测试文件 | 验证内容 |
| --- | --- | --- |
| 合同 Schema | `tests/test_contracts.py`（39） | 事实必须引用已登记证据；CONFIRMED 需两类独立实时证据；最多 3 个假设；Artifact 不可变、拒绝未知字段；Task 状态机合法/非法迁移、重试耗尽进死信；冻结样例一致性 |
| Harness + Loop + 只读 Runtime | `tests/test_orchestration.py`（24） | P0 样例端到端通过评测；白名单外工具被拒且不到达 Runtime；只读 Runtime 自身拒绝写工具；编造证据被拒后修复；工具/模型调用/Token/墙钟预算；调用前预判剩余 Token 不足时不再调用；证据不足只发缺口报告 |
| 持久化与队列 | `tests/test_orchestration_persistence.py`（63，其中 23 个需 MySQL/Redis） | fencing token 拒绝过期写入；发布原子且幂等；杀掉 Worker 后恢复并复用已成功的工具结果；P0 优先、同优先级 FIFO、预留槽位；并发认领不重复；Redis 丢失后从 MySQL 重建队列 |
| Coordinator 编排 | `tests/test_workflow.py`（32） | 路由规则；规划缺必选 Skill 被拒；Coordinator 不能调工具；汇总不能编造证据、CONCLUDE 必须带报告；追加取证轮次与 Incident 预算；依赖阻塞与级联取消；全部 Skill 失败时升级 |
| 处置闭环 | `tests/test_remediation.py`（40） | R3 必须人工审批；审批一次性且绑定状态；Safety 不通过即关闭；执行端只执行已审批动作；幂等键防重复执行；恢复验证失败升级 |
| DeepSeek 接入 | `tests/test_llm_loop.py`（36） | 错误信息不回显密钥和正文；JSON 不合法只修复一次；每次 HTTP 调用单独留痕（Token、格式错误、错误位置附近原文）；修复后仍失败也计费；结尾多余括号确定性修正且仍走全部校验；提示词契约 |

### 接入、自进化、检索与权限

| 功能点 | 测试文件 | 验证内容 |
| --- | --- | --- |
| Webhook 接入编排层 | `tests/test_orchestration_service.py` | 标签归一化为冻结快照；同一上游事件只开一个 Incident；后台线程推进到 CONCLUDED 并正常退出；重启后恢复未结束的 Incident；接入失败不影响告警落库；未接入数据源时不伪造证据 |
| Skill 自进化 | `tests/test_evolution.py` | 状态机全流程与审计记录；门槛未通过即拒绝；四眼审批；防过拟合（样例专属标识、角色声明、长度）；灰度按哈希稳定分流；影子评测不写生产存储；灰度更差时自动回滚 |
| ES 双路召回 | `tests/test_es_retrieval.py` | RRF 按名次融合；BM25 与 kNN 带同一租户过滤；Reranker 不可用时降级；索引映射（cjk 分词、cosine 向量、租户字段） |
| RBAC + ABAC | `tests/test_access.py` | 角色 × 租户 / 环境 / 服务的允许与拒绝；通配符只对管理员生效；管理员不能审批；越权访问 Incident 返回 404；本地检索不返回其他租户的分块 |

### 检索后端对比（`scripts/rag_backend_compare.py`，不计入 pytest）

本地 Docker：Elasticsearch 8.15.3 单节点，TEI 1.8 CPU 运行 bge-small-zh-v1.5（向量）与 bge-reranker-base（重排）。
100 条中文告警 query、28 份文档。和 `app/rag_eval` 的区别：文档不含任何用例的标题 / query 原文 / traceId，命中只看来源是否属于
`expectedDocs`（旧评测“内容包含任意期望词即命中”的口径偏乐观，不再用于对比）。按文档去重后取前 5。

| 配置 | Recall@5 | Hit@1 | MRR | NDCG@5 | P50 延迟 |
| --- | --- | --- | --- | --- | --- |
| 本地 BM25 | 0.870 | 0.800 | 0.877 | 0.831 | 3.6ms |
| 本地 BM25 + 规则重排（原默认） | 0.900 | 0.810 | 0.882 | 0.854 | 8.4ms |
| ES BM25 | 0.907 | 0.860 | 0.910 | 0.879 | 12ms |
| ES BM25 + kNN（RRF） | 0.833 | 0.970 | 0.985 | 0.859 | 85ms |
| ES BM25 + kNN + Reranker | 0.663 | 0.800 | 0.871 | 0.690 | 7,024ms |

结论：双路召回显著提高首位命中，但前 5 召回下降；bge-reranker-base 在该数据上全面变差，且 CPU 延迟不可接受，默认不开启。
局限：28 份文档是按用例汇总的“文档卡片”，不是真实 Runbook 全文；评测集与文档来自同一批合成用例；未在该集合上调参。

### 冻结样例自检与配置不变式

| 功能点 | 测试文件 | 验证内容 |
| --- | --- | --- |
| 样例可解 | `tests/test_fixture_suite.py` | 每个冻结样例都能被“按规则行事的脚本 Agent”解出：Coordinator 的规划必须自己通过校验（不能靠兜底计划），参考答案引用的证据都能由必选 Skill 的工具取到 |
| 配置自洽 | `tests/test_config_invariants.py` | 所有告警类型 × 优先级 × 有无变更 × 有无异常实例：首轮上限 ≥ 必选 Skill 数；首轮最坏情况 ≤ Incident 预算 |

### 真实模型回放（不计入 pytest）

`scripts/run_llm_replay.py` 用真实 DeepSeek（deepseek-chat）在冻结样例上回放，工具返回为冻结数据。
共 8 个样例：4 个合成（P0 / P1 / P2 主机 / P2 证据不足），4 个由 RCAEval 公开数据集派生（`scripts/build_rcaeval_fixture.py`，
原始遥测不入库）。最近一次（配置 1.4.0，第 11 轮，每样例 10 次）：**78/80 通过全部检查，根因相关检查 80/80**，
单次 20–33 秒、估算 ¥0.03–0.06。逐轮迭代、测量口径与局限见 `docs/config-changelog.md`。
这些样例同时用于迭代提示词，结果是开发集上的通过率，不是对未见过故障的泛化准确率。
留出测试集（`fixtures/holdout/`，取数前提交协议，代码冻结）：12 个开发集未见过的 RCAEval 案例各 3 次，**35/36 通过**。
新增覆盖 Host / Event / Business 的留出集 C（RE2-OB 资源故障）**17/30**、D（合成）**3/9**，失败分析见 `fixtures/holdout/PROTOCOL.md`。

## 既有告警平台


| 功能点 | 测试文件 | 验证内容 |
| --- | --- | --- |
| 优先级、类型、状态 | `tests/test_alert_rules.py` | P0-P3、英文别名、中文类型、未知输入兜底、全部 16 种优先级合并组合 |
| 去重指纹 | 同上 | 标签顺序和实例变化不影响指纹；服务、环境、类型不同不能误聚合 |
| Prometheus 接入转换 | 同上 | 缺少告警数组拒绝；恢复状态、时间、类型、优先级、指纹及原始输入保留 |
| 工具入队策略 | 同上 | P0/P1 台账+事件+通知；P2 台账+事件；P3 台账；没有事件不入通知任务 |
| 队列重试、死信、恢复 | `tests/test_queue_notifications.py` | 重试延迟、次数耗尽写死信、成功清理错误、重启恢复 RUNNING 任务 |
| 通知限流 | 同上 | 60 秒窗口边界、关闭限流、被限流不消耗尝试次数 |
| 通知投递 | 同上 | log、未知模式、SMTP 配置缺失、SMTP 异常、成功及重复通知幂等分支 |
| Skill 注册校验 | `tests/test_skill_validation.py` | front matter/name/workflow 缺失、目录名不一致、说明与安全边界缺失、空目录 |
| 最终采纳 | `tests/test_coordinator_gates.py` | 审查通过且绑定当前候选；置信度 0.6 边界；旧审查和拒绝审查不能放行 |
| 上下文路由与预算 | 同上 | P0-P2 上下文任务、P3 不触发；标签优先级覆盖文本猜测；预算耗尽不采纳未审查候选 |
| Redis 记忆 | `tests/test_memory.py` | 追加裁剪、TTL、替换、角色过滤、最近 N 条、读时脱敏、坏数据跳过、用户/会话隔离、不可用降级 |
| 历史摘要 | 同上 | 短历史保留、长历史压缩并保留最近八条、确定性摘要长度与脱敏 |
| RAG 评测公式 | `tests/test_rag_metrics.py` | 手算 Recall/Precision/RR/NDCG、未命中、重复文档召回率、空评测不能通过、非法数据和旧字段兼容 |
| 既有服务功能 | `tests/test_agent_services.py`、`tests/test_agent_runtime.py` | 模型配置、工具治理、轨迹、对话 Harness、候选审查与黑板更新 |
| MySQL 集成 | `tests/test_alerting.py` | 健康接口、Prometheus 落库与入队、相同指纹事件聚合；本次三项跳过 |

## 替身与验证边界

本轮新增单测不创建数据库，不启动 Redis，不调用模型、不发送邮件。数据库会话使用 Mock（可控替身），Redis 使用内存列表替身，SMTP 在发送入口拦截。它们验证业务分支和记录内容，不能证明 MySQL 事务、Redis 原子性或 SMTP 服务可用。

既有 `test_agent_services.py` 仍使用 SQLite fixture；这是遗留验证方式，不等于 MySQL 验收。本轮没有增加 SQLite 依赖。真实数据库测试只使用单独的 MySQL 测试库；测试会删除并重建表，不能连接业务库。

RAG 公式测试使用固定排名、独立手算期望值。当前 NDCG 的理想排序分母按已召回相关条目数计算；尚未改成完整金标集合的 IDCG。文档召回率按来源去重，Precision 按切片计数。它们是现有实现的计算口径，不能直接宣称满足生产金标评测标准。

Redis 分布式认领、持久化 Checkpoint 和四类独立 Skill 已在新编排层实现（见上文）；其中依赖真实 MySQL/Redis 的部分只在 CI 中验证。端到端租户隔离和真实（非冻结）工具证据链仍未实现，没有用替身“模拟通过”验收。旧告警平台默认协调器的占位安全审查不具备完整防护能力。

## 本轮回归修复

1. `parse_dt` 先把带时区时间转换为 UTC，再保存无时区 UTC 时间，避免告警窗口偏移。
2. `load_recent` 使用 Redis 负索引读取最近 N 条，零或负数限制返回空。
3. 缓存中的合法 JSON 如果不是对象（如 `null`、数组），跳过处理，避免异常中断。

## 运行方式

```bash
.venv/Scripts/python.exe -m pytest -q                  # Windows；Linux/macOS 用 .venv/bin/python
.venv/Scripts/python.exe scripts/run_llm_replay.py --runs 10   # 真实模型回放，需要 .env 中的 DEEPSEEK_API_KEY，会产生费用
python3 -m pytest -q
python3 -m pytest -q tests/test_queue_notifications.py
python3 -m pytest -q tests/test_memory.py tests/test_coordinator_gates.py
```

配置专用 MySQL 测试库后再执行全量测试。FastAPI `on_event` 弃用警告尚未处理，与本轮回归修复无关。
