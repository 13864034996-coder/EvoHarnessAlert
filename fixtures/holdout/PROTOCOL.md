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
