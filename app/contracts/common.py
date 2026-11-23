"""合同层共享枚举与基础类型。

合同层（app/contracts）只依赖 Pydantic，不依赖数据库、Redis 或模型服务。
Harness、Agent Loop、Runtime 和离线回放都引用这里的定义，保证三者之间
只通过 Action / Observation / Artifact / Task 这几种结构交互。
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict

# 复用告警接入链路已有的优先级与类型枚举，避免出现两套 P0-P3 定义。
from app.core.enums import AlertType, Severity

__all__ = [
    "AlertType",
    "Capability",
    "ContractModel",
    "EvidenceKind",
    "RiskLevel",
    "Severity",
    "WRITE_RISK_LEVELS",
]


class ContractModel(BaseModel):
    """所有合同对象的基类：不可变、拒绝未知字段。

    - frozen：Artifact 等对象一旦发布不能被原地修改，只能产生新版本；
    - extra="forbid"：模型输出多出来的字段直接判为不合法，而不是被静默丢弃。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")


class Capability(str, Enum):
    """可被动态认领的取证能力（文档第 0 章 claimable_capabilities）。"""

    METRICS = "metrics"
    LOGS = "logs"
    TRACES = "traces"
    DATABASE = "database"
    DEPENDENCY = "dependency"
    CHANGE = "change"
    CODE_ANALYSIS = "code_analysis"
    HOST = "host"


class EvidenceKind(str, Enum):
    """证据来源类型。用于判断“至少两类独立证据”。"""

    METRICS = "metrics"
    LOGS = "logs"
    TRACES = "traces"
    CHANGE = "change"
    CODE = "code"
    HOST = "host"
    DATABASE = "database"
    DEPENDENCY = "dependency"
    BUSINESS = "business"
    # 知识库只提供排查路线，不能参与“确认根因”的证据计数。
    KNOWLEDGE = "knowledge"
    # 处置动作的执行记录（例如回滚执行日志），同样不能用来确认根因。
    ACTION = "action"


class RiskLevel(str, Enum):
    """动作风险等级（文档 17.2）。与 P0-P3 优先级是两个维度。"""

    R0 = "R0"  # 只读查询，Agent 可自动执行
    R1 = "R1"  # 通知、建工单、生成报告
    R2 = "R2"  # 单实例重启、临时扩容：Safety 审查 + 白名单
    R3 = "R3"  # 回滚、切流、改配置、数据库操作：人工审批
    R4 = "R4"  # 删除数据、批量变更：Agent 永久禁止


# 会改变外部系统状态的风险等级；这些动作必须带幂等键。
WRITE_RISK_LEVELS = frozenset({RiskLevel.R1, RiskLevel.R2, RiskLevel.R3, RiskLevel.R4})
