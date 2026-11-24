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
