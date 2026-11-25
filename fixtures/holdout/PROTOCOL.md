# 留出测试集协议（2026-11-24，先于取数提交）

本文件在下载和查看任何留出案例数据之前提交，用来证明案例选择和评测规则不是看过结果后才定的。

## 冻结范围

- Agent 侧代码（`app/`：提示词、Harness、编排、预算配置 1.4.0）冻结在提交 `5bfb671`，留出评测期间不修改。
- 允许修改的只有数据转换脚本 `scripts/build_rcaeval_fixture.py`：为了读取 Train Ticket 系统的数据格式（HTTP 状态码、
  服务命名）必须做适配。适配只改变“怎么从原始遥测算统计摘要”，不读取标注来决定证据内容。

## 案例选择（规则先定，不按信号强弱挑选）

来源：RCAEval（WWW 2025），与开发集同一数据集，但案例互不重叠。

1. **同系统、未见过的故障组合（6 个）**：RE3-OB 中开发集没有出现过的（根因服务, 故障类型）组合，各取第 2 次重复：
   `re3ob_adservice_f3_2`、`re3ob_adservice_f5_2`、`re3ob_emailservice_f1_2`、`re3ob_emailservice_f2_2`、
   `re3ob_emailservice_f3_2`、`re3ob_emailservice_f4_2`。
2. **未见过的系统（4 个）**：RE3-TT（Train Ticket，Java / HTTP，与开发集的 Online Boutique 完全不同），每个
   （根因服务, 故障类型）按字典序取前 4 个组合的第 1 次重复：
   `re3tt_ts-auth-service_f1_1`、`re3tt_ts-auth-service_f2_1`、`re3tt_ts-auth-service_f3_1`、`re3tt_ts-auth-service_f4_1`。

## 转换失败的处理

转换脚本有一条自检：告警方（故障段失败调用最多的服务）的失败调用链必须能指向根因服务，否则拒绝生成样例。
留出集中被拒绝的案例**不替换、不删除**，在结果中单列为“无法转换”，并说明原因。

## 评测

- 每个案例跑 3 次真实回放（DeepSeek deepseek-chat），一次性跑完，中途不改任何代码或提示词。
- 主指标：全部检查通过的运行数 / 总运行数（不含无法转换的案例，并同时报告含这些案例时的口径）。
- 同时报告：根因相关检查通过数、Incident 收敛数、每案例 3 次中的通过次数。
- 结果无论好坏都记录到 `docs/config-changelog.md`，不重跑挑选。

## 补充（2026-11-24，先于取数提交）：留出集 B

转换结果：留出集 A 的 4 个 RE3-TT 案例**无法转换**，按上文规则不替换、单列报告。原因：Train Ticket 的调用链没有状态码
（`statusCode` 全部为空）；有错误率指标的 4 个服务不含根因服务，且注入后这些指标全部为空值；故障表现为全站调用量
下降约 95%，唯一的直接信号是根因服务的异常日志。转换脚本按“调用链失败”构造告警和证据，无法套用；若要支持，需要在
看过数据之后新设计一种告警规则，违背先定规则的原则，因此本轮不做。

为使可评测案例不少于 10 个，新增留出集 B（与 A 分开报告，也报告合并口径）：A 中 6 个 RE3-OB 组合各取第 3 次重复：
`re3ob_adservice_f3_3`、`re3ob_adservice_f5_3`、`re3ob_emailservice_f1_3`、`re3ob_emailservice_f2_3`、
`re3ob_emailservice_f3_3`、`re3ob_emailservice_f4_3`。评测方式与 A 相同（每案例 3 次，一次性跑完，不改代码）。
B 与 A 是同一故障组合的不同重复，二者相关，不能当作 12 个独立场景。

## 记录（2026-11-24）：基础设施故障重跑

首次运行中，从 `re3ob_adservice_f5_2` 第 3 次起网络中断（`DeepSeek 网络错误：ConnectError / RemoteProtocolError`），
共 28 次运行未能完成模型调用（其中 27 次模型调用为 0）。这些运行不是 Agent 的判断结果，判为无效并重跑；
有效的 8 次运行（adservice_f3_2、f3_3 各 3 次，adservice_f5_2 前 2 次）保留原结果，不重跑。重跑期间代码不变。

## 记录（2026-11-24）：账户余额耗尽，评测中断

重跑过程中 DeepSeek 返回 HTTP 402（insufficient_balance_error）。`re3ob_emailservice_f2/f3/f4` 的 A、B 两组共 18 次运行
因此未得到模型判断，另有 2 次运行再次遇到网络错误，均判为无效。截至此时的有效结果：6 个案例、16 次运行。
其余 6 个案例待账户充值后按同一冻结代码补跑，不改任何代码或提示词。

## 结果（2026-11-24）

Agent 代码冻结在 `5bfb671`，评测期间未改动。每案例取按时间顺序的前 3 次有效运行
（有效 = 得到了模型判断；网络中断或余额不足导致失败的运行判为无效；网络错误经自动重试后成功的运行计为有效）。

| 组合（开发集未见过） | 留出集 A（第 2 次重复） | 留出集 B（第 3 次重复） |
| --- | --- | --- |
| adservice F3 | 3/3 | 3/3 |
| adservice F5 | 3/3 | 3/3 |
| emailservice F1 | 3/3 | 3/3 |
| emailservice F2 | 2/3 | 3/3 |
| emailservice F3 | 3/3 | 3/3 |
| emailservice F4 | 3/3 | 3/3 |
| **合计** | **17/18** | **18/18** |

- 合并 35/36 次运行通过全部检查，根因检查 35/36；按案例看 11/12 个案例 3 次全过。
- 唯一失败：emailservice F2（A）的一次运行，最终报告的根因假设没有引用 emailservice 的日志证据，未命中根因检查。
- 因重跑多出的 2 次有效运行也都通过（含这 2 次为 37/38）。
- 平均 30.7 秒 / 次，有效运行估算共 ¥1.33。
- 无法转换：RE3-TT 4 个案例（见上文“补充”）。若把它们计为失败，12+4 个预选案例中 11 个 3 次全过。
- 局限：A、B 是同 6 个故障组合的不同重复，彼此相关；全部来自 Online Boutique 一个系统。

## 补充（2026-11-25，先于取数和编写样例提交）：留出集 C / D——覆盖 Host、Event、Business Skill

A / B 只路由到 Problem Skill，自进化门槛对其他 Skill 只能记“不适用”。本节补齐。Agent 侧代码冻结在提交本节时的 HEAD；
评测期间只允许修改数据转换脚本和新增样例文件。

### 留出集 C（公开数据，Host + Problem）

- 来源：RCAEval RE2-OB（资源类故障，开发集与 A / B 均未使用 RE2）。
- 选择规则：5 个根因服务（checkoutservice、currencyservice、emailservice、productcatalogservice、recommendationservice）
  × 故障 {cpu, mem}，各取第 1 次重复，共 10 个案例。不选 disk（数据集只有 cartservice / redis 有磁盘 IO 指标）、
  delay / loss / socket（非主机资源类）。
- 告警构造（不读标注）：注入后 CPU、内存两类容器指标相对注入前上升倍数最大的容器，生成 P1 HOST 告警
  （problem_hosts = 该容器）。路由规则因此要求 Host + Problem 两个 Skill。
- 期望：根因为标注的根因服务；必须引用该服务的主机指标证据；若该服务的依赖指标（延迟或被调用失败）有变化
  （延迟 ≥ 1.2 倍或注入后出现失败调用），同时必须引用依赖证据。
- 无法转换：告警容器不是根因服务（资源信号没有指向根因）时拒绝生成，单列报告，不替换。

### 留出集 D（合成，Event / Business）

公开数据没有变更记录和业务漏斗，Event、Business Skill 只能用合成样例覆盖。样例由迭代提示词的同一作者编写，
证据强度弱于公开数据，结果单独报告。三个场景在编写前确定如下：

1. `ho-p1-pricing-flag-event`：P1 EVENT 告警。配置中心开关打开新定价规则后，华东地区下单校验失败上升；
   根因为该配置变更。路由：Event + Problem + Business。
2. `ho-p1-payment-channel-business`：P1 BUSINESS 告警。支付成功率下降，根因为第三方支付渠道自身降级；
   同时段有一次无关的发布（只改了文案），根因假设不得以它为支持证据。路由：Business + Problem + Event。
3. `ho-p2-deploy-noise-event`：P2 EVENT 告警。发布后的自动检查报“错误数偏高”，但错误率与发布前和前 7 天同时段一致，
   不存在故障；证据不足以支持任何根因（root_cause 为 null）。路由：Event + Problem。

### 评测

与 A / B 相同：每个案例 3 次真实回放，一次性跑完，不改代码；基础设施失败（网络、余额）的运行判为无效后补跑。
C、D 分开报告，不与 A / B 合并成一个数字。

## 结果（2026-11-25）：留出集 C / D

代码冻结在 `ab20974`，每案例 3 次，无基础设施失败。估算共 ¥1.32，平均 23 秒 / 次。

| 留出集 | 结果 | 按案例 |
| --- | --- | --- |
| C（RE2-OB 资源故障，Host + Problem） | **17/30** | emailservice-cpu、recommendationservice-mem 3/3；currencyservice-mem、productcatalogservice-cpu 0/3；其余 1–2/3 |
| D（合成 Event / Business） | **3/9** | 支付渠道（Business）3/3；定价开关（Event）0/3；发布后误报（Event）0/3 |

失败分析（只做归因，不改期望、不重新计分）：

1. **C：定位到了正确的容器，但结论过于保守或证据不全。** 13 次失败中，模型都把告警容器自身列为原因候选，但其中
   10 次只标 HYPOTHESIS（没有 LIKELY），另有多次没有查询该服务自身的延迟 / 被调用失败（依赖证据）。1.4.0 加入的
   “无法与竞争原因区分时只能标 HYPOTHESIS”规则在只有主机指标的场景下让模型不敢下结论——开发集里没有这类样例，
   这是开发集上的改动在新场景下的副作用。
2. **D 定价开关：诊断正确，缺地区对照。** 3 次都把配置变更判为 LIKELY 根因，但都没有按地区分组对照
   （`met_region_split`），而期望要求它作为根因证据。
3. **D 发布后误报：样例期望设计有歧义。** 期望写的是“不应有任何 LIKELY 结论”，但 3 次运行给出的 LIKELY 结论是
   “告警由绝对计数阈值在晚高峰误触发，错误比例未恶化”——这正是告警发生的真实原因，参考答案的 gaps 里也写了同样的话。
   按协议不修改期望、仍计为失败，但这 3 次不应理解为模型判断错误。

结论：A / B（代码级故障、调用方告警）上的高通过率没有推广到资源类主机告警和 Event 告警。
后续改进必须在开发集上进行（例如把 RE2-OB 其他重复加入开发集），再用新的、未使用过的重复做留出评测；
不能在留出集 C / D 上调提示词后重新报告。

## 补充（2026-11-25，先于取数、迭代和编写样例提交）：修复 Host / Event 场景的开发集与新留出集 E

C / D 的结果作为历史记录保留，不重新计分、不在其上调提示词。修复只在开发集上迭代，最后用从未使用过的留出集 E 评测一次。

### 样例设计修正（在构建新数据之前，统一用于新开发集和留出集 E）

1. Host 样例：服务自身延迟改由 `metrics.query_range(metric=p99_latency_ms)` 提供（证据 `met_<svc>_latency`），根因证据
   改为“主机指标 + 自身延迟”（延迟有变化时）；C 中要求对告警服务自身调用 `metrics.query_dependency` 不合理。
2. 误报类样例：期望根因为“告警规则误报”（LIKELY 及以上，引用错误比例与流量 / 基线证据），不再用 root_cause = null；
   D 中的 `ho-p2-deploy-noise-event` 期望设计有歧义。

### 新开发集（用于迭代）

- RCAEval RE2-OB：与 C 相同的 5 个服务 × {cpu, mem}，取**第 2 次**重复（10 个），host 模式转换。
- 合成 Event：`dv-p1-canary-config-event`（连接池配置只下发到部分 Pod，按 Pod 对照）、
  `dv-p2-cache-config-region-event`（缓存配置只作用于一个地区，延迟上升）、`dv-p2-alert-false-positive-event`（流量高峰误报）。

### 留出集 E（迭代前构建并提交，迭代期间不运行）

- RCAEval RE2-OB：同 5 个服务 × {cpu, mem}，取**第 3 次**重复（10 个）。
- 合成 Event：`he-p1-flag-version-event`（功能开关只对新版本生效）、`he-p2-alert-baseline-noise-event`
  （告警基线窗口选错导致误报）。
- 评测：代码冻结后每案例 3 次，一次性跑完；转换失败的单列，不替换。

## 记录（2026-11-25）：留出集 E 评测被余额耗尽中断

Agent 代码冻结在 `f4f5d76`。运行到 `re2ob_currencyservice_cpu_3` 第 3 次时 DeepSeek 返回 HTTP 402（余额不足），
之后 10 次运行未得到模型判断，判为无效。已完成的有效运行：checkoutservice-cpu-3 2/3、checkoutservice-mem-3 3/3、
currencyservice-cpu-3 2/2（共 7/8）。充值后用同一冻结代码补跑其余运行，期间不改任何代码。
