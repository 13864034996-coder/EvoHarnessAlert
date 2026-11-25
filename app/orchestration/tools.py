"""工具注册表与 Agent 工具白名单。

工具的风险等级以注册表为准，不采信模型在 ActionProposal 里自报的 risk_level：
模型把回滚写成 R0 也没用，Harness 只按这里的定义判断。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.contracts.common import Capability, RiskLevel
from app.contracts.decision import SkillName
from app.contracts.task import TaskBudget


@dataclass(frozen=True)
class ToolSpec:
    name: str
    risk_level: RiskLevel
    capability: Capability | None  # 该工具产出的取证能力；写工具为 None


_SPECS = [
    # 只读取证工具（R0）
    ToolSpec("metrics.query_range", RiskLevel.R0, Capability.METRICS),
    ToolSpec("metrics.compare_baseline", RiskLevel.R0, Capability.METRICS),
    ToolSpec("metrics.query_dependency", RiskLevel.R0, Capability.DEPENDENCY),
    ToolSpec("elasticsearch.search_logs", RiskLevel.R0, Capability.LOGS),
    ToolSpec("elasticsearch.aggregate_errors", RiskLevel.R0, Capability.LOGS),
    ToolSpec("trace.aggregate_error_path", RiskLevel.R0, Capability.TRACES),
    ToolSpec("trace.query_by_trace_id", RiskLevel.R0, Capability.TRACES),
    ToolSpec("deploy.list_recent", RiskLevel.R0, Capability.CHANGE),
    ToolSpec("config.diff", RiskLevel.R0, Capability.CHANGE),
    ToolSpec("repo.read_diff", RiskLevel.R0, Capability.CODE_ANALYSIS),
    ToolSpec("host.read_metrics", RiskLevel.R0, Capability.HOST),
    ToolSpec("db.read_locks", RiskLevel.R0, Capability.DATABASE),
    ToolSpec("knowledge.search", RiskLevel.R0, None),
    ToolSpec("business.query_funnel", RiskLevel.R0, None),
    # 有副作用的工具
    ToolSpec("ticket.create", RiskLevel.R1, None),
    ToolSpec("host.restart", RiskLevel.R2, None),
    ToolSpec("rollback_release", RiskLevel.R3, None),
    ToolSpec("config.update", RiskLevel.R3, None),
]

TOOL_REGISTRY: dict[str, ToolSpec] = {spec.name: spec for spec in _SPECS}


@dataclass(frozen=True)
class ToolArg:
    name: str
    description: str
    required: bool = True
    enum: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolDoc:
    """给模型看的工具说明（相当于 MCP 的工具 Schema）：只描述用途和参数含义，不包含任何答案。"""

    description: str
    args: tuple[ToolArg, ...] = ()
    # 证据 attributes 里可用于恢复验证阈值比较的数值字段（相当于工具的输出 Schema）。
    numeric_outputs: tuple[str, ...] = ()


_SERVICE =ToolArg("service", "服务 ID，例如告警里的 service_id 或证据中出现的下游服务名")
TOOL_DOCS: dict[str, ToolDoc] = {
    "metrics.query_range": ToolDoc("查询服务指标的时间序列，返回异常窗口、基线和变化率", (
        _SERVICE,
        ToolArg("metric", "指标名", enum=("http_5xx_ratio", "p99_latency_ms", "request_rate")),
        ToolArg("phase", "取数阶段；处置后的恢复验证填 after_remediation", required=False,
                enum=("incident", "after_remediation")),
    ), numeric_outputs=("current_ratio", "baseline_ratio")),
    "metrics.compare_baseline":ToolDoc("按维度分组对比当前与基线，用于做对照组（例如新旧版本）", (
        _SERVICE, ToolArg("group_by", "分组维度", enum=("version", "pod", "region")),
    )),
    "metrics.query_dependency": ToolDoc("查询某个下游依赖自身的错误率和延迟", (_SERVICE,)),
    "elasticsearch.aggregate_errors": ToolDoc("对服务错误日志做聚类，返回错误簇、计数、首次出现时间和样本 Trace ID", (_SERVICE,)),
    "elasticsearch.search_logs": ToolDoc("按主机检索日志（适合网关、单个 Pod）", (
        ToolArg("host", "主机、网关或 Pod 名称"),
    )),
    "trace.aggregate_error_path": ToolDoc("聚合失败调用链，返回主要错误路径和慢节点", (_SERVICE,)),
    "trace.query_by_trace_id": ToolDoc("按 Trace ID 查询单条调用链", (ToolArg("trace_id", "Trace ID"),)),
    "deploy.list_recent": ToolDoc("列出服务最近的发布记录（版本、批次、已更新实例数）", (_SERVICE,)),
    "config.diff": ToolDoc("查看某次变更的配置中心 / 开关改动", (ToolArg("change_id", "变更单号，见告警 change_ids"),)),
    "repo.read_diff": ToolDoc("只读查看某次变更的代码 diff，返回文件行号和关键改动", (
        ToolArg("change_id", "变更单号，见告警 change_ids"),
        ToolArg("symbol", "关注的类或方法名，可选", required=False),
    )),
    "host.read_metrics": ToolDoc("读取主机 / Pod 的 CPU、内存、重启、网络等运行时指标", (
        ToolArg("host", "Pod 或主机名，例如告警 problem_hosts 中的实例"),
    )),
    "db.read_locks": ToolDoc("只读查看数据库锁等待", (ToolArg("instance", "数据库实例"),)),
    "knowledge.search": ToolDoc("检索已发布的 Runbook / 接口文档（只提供排查路线，不能单独确认根因）", (
        _SERVICE, ToolArg("query", "检索语句", required=False),
    )),
    "business.query_funnel": ToolDoc("查询业务漏斗（下单、校验、创建、支付）的成功量与基线", (
        _SERVICE,
        ToolArg("phase", "取数阶段；处置后的恢复验证填 after_remediation", required=False,
                enum=("incident", "after_remediation")),
    ), numeric_outputs=("current_per_min", "baseline_per_min")),
    "ticket.create": ToolDoc("创建工单（R1）", (ToolArg("title", "工单标题"),)),
    "host.restart": ToolDoc("重启单个无状态实例（R2）", (ToolArg("pod", "Pod 名称"),)),
    "rollback_release": ToolDoc("回滚服务到指定版本（R3，必须人工审批）", (
        _SERVICE, ToolArg("target_version", "回滚目标版本"),
    )),
    "config.update": ToolDoc("修改配置（R3，必须人工审批）", (ToolArg("key", "配置项"), ToolArg("value", "新值"))),
}


ROLE_SKILL = "skill"              # 四类流程 Skill
ROLE_EVIDENCE = "evidence"        # 单一能力的专家 Agent（如代码分析）
ROLE_COORDINATOR = "coordinator"  # 只出决策，不调工具
ROLE_REMEDIATION = "remediation"  # 只产出处置计划
ROLE_SAFETY = "safety"            # 只产出审查结论
ROLE_EXECUTOR = "executor"        # 确定性执行器：只执行已授权的动作
ROLE_VERIFIER = "verifier"        # 确定性验证器：按计划阈值只读取数
DECISION_ROLES = frozenset({ROLE_COORDINATOR, ROLE_REMEDIATION, ROLE_SAFETY})

# 文档 17.2：R2 只有命中白名单时 Safety 才能单独放行，其余一律人工审批。
R2_SAFETY_ALLOWLIST = frozenset({"host.restart"})

# 文档 0 章 problem_skill_p0_limits / 13.0 表格 / 9.3 表格
_DEFAULT_BUDGET = TaskBudget(model_calls=3, tool_calls=12, input_tokens=26000, output_tokens=3500, wall_clock_seconds=180)


@dataclass(frozen=True)
class AgentProfile:
    """一个 Agent（或 Skill）被 Harness 授予的能力边界。"""

    name: str
    skill_version: str
    allowed_tools: frozenset[str]
    max_risk: RiskLevel = RiskLevel.R0  # 当前阶段所有 Agent 只读
    role: str = ROLE_SKILL
    budget: TaskBudget = _DEFAULT_BUDGET


PROBLEM_ALERT_SKILL = AgentProfile(
    name="problem-alert-agent",
    skill_version="problem-alert-skill@1.2.0",  # 1.2.0：资源类告警查询服务自身延迟与错误
    allowed_tools=frozenset({
        "metrics.query_range",
        "metrics.compare_baseline",
        "metrics.query_dependency",
        "elasticsearch.search_logs",
        "elasticsearch.aggregate_errors",
        "trace.aggregate_error_path",
        "trace.query_by_trace_id",
        "deploy.list_recent",
        "config.diff",
        "repo.read_diff",
        "host.read_metrics",
        "knowledge.search",
    }),
    budget=TaskBudget(model_calls=3, tool_calls=12, input_tokens=14000, output_tokens=2200, wall_clock_seconds=180),
)

# Skill 预算（config_version 1.4.0，见 docs/config-changelog.md）：按“实测最大值 + 一次格式修复”定额。
# 30 次真实 P0 回放：Problem 单任务最多 9.2K / 1.4K，Event / Business / Host 最多 6.5K-8.7K / 1.0K；
# 单次调用最大约 3.7K / 0.9K。原值 20K-26K / 3K-3.5K 约为实测的 3 倍，按上限预留时 P1/P2 根本排不下必选 Skill。

EVENT_ALERT_SKILL = AgentProfile(
    name="event-alert-agent",
    skill_version="event-alert-skill@1.2.0",  # 1.2.0：可查询指标时间序列（判断计数类告警是否误报）
    allowed_tools=frozenset({
        "deploy.list_recent", "config.diff", "repo.read_diff", "metrics.compare_baseline",
        "metrics.query_range", "elasticsearch.aggregate_errors", "knowledge.search",
    }),
    budget=TaskBudget(model_calls=3, tool_calls=10, input_tokens=12000, output_tokens=1800, wall_clock_seconds=180),
)

BUSINESS_ALERT_SKILL = AgentProfile(
    name="business-alert-agent",
    skill_version="business-alert-skill@1.0.0",
    allowed_tools=frozenset({"business.query_funnel", "metrics.query_range", "trace.aggregate_error_path", "knowledge.search"}),
    budget=TaskBudget(model_calls=3, tool_calls=9, input_tokens=12000, output_tokens=1800, wall_clock_seconds=180),
)

HOST_ALERT_SKILL = AgentProfile(
    name="host-alert-agent",
    skill_version="host-alert-skill@1.1.0",  # 1.1.0：判断节点根因时必须做跨节点实例对照
    allowed_tools=frozenset({"host.read_metrics", "metrics.compare_baseline", "elasticsearch.search_logs", "knowledge.search"}),
    budget=TaskBudget(model_calls=3, tool_calls=10, input_tokens=12000, output_tokens=1800, wall_clock_seconds=180),
)

CODE_ANALYSIS_AGENT = AgentProfile(
    name="code-analysis-agent",
    skill_version="code-analysis-agent@1.0.0",
    allowed_tools=frozenset({"repo.read_diff"}),
    role=ROLE_EVIDENCE,
    budget=TaskBudget(model_calls=2, tool_calls=4, input_tokens=18000, output_tokens=2000, wall_clock_seconds=120),
)

COORDINATOR = AgentProfile(
    name="coordinator",
    skill_version="coordinator@1.0.0",
    allowed_tools=frozenset(),  # 文档 0 章 coordinator_can_execute_tools: false
    role=ROLE_COORDINATOR,
    # 规划：实测单次 1.2K / 0.6K；按“一次调用 + 一次修复”取 4K / 1.5K（1.4.0 前为 8K / 1.5K）。
    budget=TaskBudget(model_calls=1, tool_calls=0, input_tokens=4000, output_tokens=1500, wall_clock_seconds=60),
)

REMEDIATION_AGENT = AgentProfile(
    name="remediation-agent",
    skill_version="remediation-agent@1.0.0",
    allowed_tools=frozenset({"knowledge.search"}),  # 检索 Runbook；不能调用任何写工具
    role=ROLE_REMEDIATION,
    budget=TaskBudget(model_calls=2, tool_calls=2, input_tokens=12000, output_tokens=2000, wall_clock_seconds=120),
)

SAFETY_AGENT = AgentProfile(
    name="safety-agent",
    skill_version="safety-agent@1.0.0",
    allowed_tools=frozenset(),  # 只看计划、报告和证据，不取数、不执行
    role=ROLE_SAFETY,
    budget=TaskBudget(model_calls=1, tool_calls=0, input_tokens=10000, output_tokens=2000, wall_clock_seconds=60),
)

EXECUTOR = AgentProfile(
    name="action-executor",
    skill_version="action-executor@1.0.0",
    allowed_tools=frozenset({"rollback_release", "config.update", "host.restart", "ticket.create"}),
    max_risk=RiskLevel.R3,  # 上限 R3；每次执行仍需编排层按审批记录逐个授权
    role=ROLE_EXECUTOR,
    # 不调用模型：Token 用量恒为 0；model_calls 表示允许的执行步数。
    budget=TaskBudget(model_calls=4, tool_calls=3, input_tokens=1, output_tokens=1, wall_clock_seconds=300),
)

VERIFIER = AgentProfile(
    name="recovery-verifier",
    skill_version="recovery-verifier@1.0.0",
    allowed_tools=frozenset({"metrics.query_range", "metrics.compare_baseline", "business.query_funnel",
                             "trace.aggregate_error_path"}),
    role=ROLE_VERIFIER,
    # 最多 3 个动作 × 每个 3 项检查 = 9 次取数，再加 1 步发布报告。
    budget=TaskBudget(model_calls=10, tool_calls=9, input_tokens=1, output_tokens=1, wall_clock_seconds=600),
)

# 汇总任务预算（config_version 1.3.0，见 docs/config-changelog.md）：
# 按“一次正常调用 + 一次格式修复”定额。真实 DeepSeek 回放 15 次汇总调用：正常调用输入 4.0K-4.4K、
# 输出 1.0K-1.2K；修复调用要带上一次回复，输入最高 5.3K。两次合计约 9.7K / 2.3K，取 12K / 3K。
# （1.2.0 的 16K 依据的是“单次决策”的 Token 总和，其中已含一次格式修复，被误读成单次调用。）
# 规划步骤用 COORDINATOR.budget。
COORDINATOR_SYNTHESIS_BUDGET = TaskBudget(model_calls=1, tool_calls=0, input_tokens=12000, output_tokens=3000,
                                          wall_clock_seconds=90)

SKILL_PROFILES: dict[SkillName, AgentProfile] = {
    SkillName.PROBLEM: PROBLEM_ALERT_SKILL,
    SkillName.EVENT: EVENT_ALERT_SKILL,
    SkillName.BUSINESS: BUSINESS_ALERT_SKILL,
    SkillName.HOST: HOST_ALERT_SKILL,
}
CAPABILITY_PROFILES: dict[Capability, AgentProfile] = {
    Capability.CODE_ANALYSIS: CODE_ANALYSIS_AGENT,
}
PROFILES_BY_VERSION: dict[str, AgentProfile] = {
    p.skill_version: p for p in [*SKILL_PROFILES.values(), *CAPABILITY_PROFILES.values(), COORDINATOR,
                                 REMEDIATION_AGENT, SAFETY_AGENT, EXECUTOR, VERIFIER]
}

_RISK_ORDER = [RiskLevel.R0, RiskLevel.R1, RiskLevel.R2, RiskLevel.R3, RiskLevel.R4]


def risk_exceeds(level: RiskLevel, ceiling: RiskLevel) -> bool:
    return _RISK_ORDER.index(level) > _RISK_ORDER.index(ceiling)


# 自进化产生的 Skill 版本在运行期注册（候选、灰度、新激活版本）；代码里的版本始终可用，便于回滚。
EXTRA_PROFILES: dict[str, AgentProfile] = {}


def profile_for_version(skill_version: str) -> AgentProfile:
    profile = PROFILES_BY_VERSION.get(skill_version) or EXTRA_PROFILES.get(skill_version)
    if profile is None:
        raise KeyError(f"未注册的 Skill 版本: {skill_version}")
    return profile
