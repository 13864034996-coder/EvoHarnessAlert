from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def now() -> datetime:
    return datetime.utcnow()


class UserAccount(Base):
    """
    用户账号表。

    用于保存系统登录用户、密码哈希以及角色权限信息。
    """

    __tablename__ = "user_accounts"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    # 唯一，登录时按用户名查询
    username: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
    )

    display_name: Mapped[str] = mapped_column(
        String(128),
    )

    # 只存哈希，不存明文
    password_hash: Mapped[str] = mapped_column(
        String(128),
    )

    # 逗号分隔，例如 ROLE_ADMIN,ROLE_OPERATOR
    roles_csv: Mapped[str] = mapped_column(
        String(256),
        default="ROLE_ADMIN",
    )

    # ABAC 属性：{"tenants": [...], "environments": [...], "services": [...]}；为空表示没有任何授权。
    attributes_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )

    @property
    def roles(self) -> list[str]:
        """
        将 roles_csv 转换成角色列表。

        例如：
        "ROLE_ADMIN,ROLE_OPERATOR"

        转换为：
        ["ROLE_ADMIN", "ROLE_OPERATOR"]
        """

        return [
            role
            for role in self.roles_csv.split(",")
            if role
        ]

    @roles.setter
    def roles(
        self,
        value: list[str] | set[str],
    ) -> None:
        """
        设置用户角色。

        输入 list/set 后：
        1. 对角色排序。
        2. 使用逗号连接。
        3. 保存到 roles_csv。
        """

        self.roles_csv = ",".join(
            sorted(value)
        )


class AlertSource(Base):
    """
    告警来源表。

    用于记录告警来自哪个外部系统，例如：
    - Prometheus
    - Grafana
    - CloudWatch
    - 自定义 Webhook
    """

    __tablename__ = "alert_sources"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    # 全局唯一，例如 prometheus
    name: Mapped[str] = mapped_column(
        String(128),
        unique=True,
        index=True,
    )

    kind: Mapped[str] = mapped_column(
        String(64),
        default="webhook",
    )

    description: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )


class AlertEvent(Base):
    """
    原始告警事件表。

    每收到一条外部告警，通常都会创建一条 AlertEvent。

    AlertEvent 更偏向“事实记录”：
    保存原始告警、标签、状态、严重等级以及原始 Payload。
    """

    __tablename__ = "alert_events"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    source_id: Mapped[int] = mapped_column(
        ForeignKey("alert_sources.id"),
        index=True,
    )

    external_id: Mapped[str] = mapped_column(
        String(256),
        default="",
        index=True,
    )

    # 由来源、标题、labels 计算，用于去重和 Incident 聚合
    fingerprint: Mapped[str] = mapped_column(
        String(256),
        index=True,
    )

    title: Mapped[str] = mapped_column(
        String(256),
    )

    description: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    # 例如 {"service": "payment", "instance": "10.0.0.1", "severity": "P1"}
    labels_json: Mapped[str] = mapped_column(
        Text,
        default="{}",
    )

    # summary、description、runbook_url 等附加信息
    annotations_json: Mapped[str] = mapped_column(
        Text,
        default="{}",
    )

    # 标准化后的告警优先级：P0 / P1 / P2 / P3。
    severity: Mapped[str] = mapped_column(
        String(32),
        index=True,
    )

    # 告警类型：PROBLEM / BUSINESS / EVENT / HOST。
    alert_type: Mapped[str] = mapped_column(
        String(32),
        default="PROBLEM",
        index=True,
    )

    # FIRING / RESOLVED
    status: Mapped[str] = mapped_column(
        String(32),
        index=True,
    )

    starts_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
    )

    ends_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
    )

    # 外部系统提交的完整原始 Payload，用于审计和分析回放
    raw_payload_json: Mapped[str] = mapped_column(
        Text,
        default="{}",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
        index=True,
    )

    source: Mapped[AlertSource] = relationship()


class Incident(Base):
    """
    事件/故障表。

    多条相同或相关的 AlertEvent
    可以聚合成一个 Incident。

    AlertEvent 表示“发生了一条告警”，
    Incident 表示“当前正在处理的一个故障事件”。
    """

    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    # 相同 incident_key 的告警聚合到同一个 Incident
    incident_key: Mapped[str] = mapped_column(
        String(256),
        unique=True,
        index=True,
    )

    severity: Mapped[str] = mapped_column(
        String(32),
        index=True,
    )

    # Incident 类型：PROBLEM / BUSINESS / EVENT / HOST。
    alert_type: Mapped[str] = mapped_column(
        String(32),
        default="PROBLEM",
        index=True,
    )

    # OPEN / ACKNOWLEDGED / RESOLVED
    status: Mapped[str] = mapped_column(
        String(32),
        index=True,
    )

    owner: Mapped[str] = mapped_column(
        String(128),
        default="未分派",
    )

    summary: Mapped[str] = mapped_column(
        Text,
    )

    impact: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    root_cause_hint: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    runbook_hint: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    alert_count: Mapped[int] = mapped_column(
        Integer,
        default=1,
    )

    last_alert_id: Mapped[int] = mapped_column(
        Integer,
        index=True,
    )

    acknowledged_by: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
    )

    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
    )

    resolved_by: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
    )

    resolved_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
        index=True,
    )


class IncidentNote(Base):
    """
    Incident 人工处置记录表。

    用于记录 Incident 的操作时间线，例如：
    - 谁接手了事件
    - 做了什么操作
    - 添加了什么备注
    - 为什么关闭事件
    """

    __tablename__ = "incident_notes"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    incident_id: Mapped[int] = mapped_column(
        ForeignKey("incidents.id"),
        index=True,
    )

    actor: Mapped[str] = mapped_column(
        String(128),
    )

    note: Mapped[str] = mapped_column(
        Text,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )


class NotificationRecord(Base):
    """
    告警通知发送记录。

    用于记录：
    - 通知发送给谁
    - 使用什么渠道
    - 是否发送成功
    - 实际发送内容

    可以作为通知审计日志。
    """

    __tablename__ = "notification_records"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    alert_id: Mapped[int] = mapped_column(
        Integer,
        index=True,
    )

    # P3 告警可能没有 Incident，因此允许为空
    incident_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        index=True,
    )

    # email / webhook / slack / sms
    channel: Mapped[str] = mapped_column(
        String(64),
    )

    recipient: Mapped[str] = mapped_column(
        String(256),
    )

    # SUCCESS / FAILED
    status: Mapped[str] = mapped_column(
        String(32),
    )

    message: Mapped[str] = mapped_column(
        Text,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )


class LedgerRecord(Base):
    """
    告警台账写入记录。

    用于记录某条告警是否已经成功写入
    外部文件、Excel、CSV 或其他台账系统。
    """

    __tablename__ = "ledger_records"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    alert_id: Mapped[int] = mapped_column(
        Integer,
        index=True,
    )

    file_path: Mapped[str] = mapped_column(
        String(512),
    )

    status: Mapped[str] = mapped_column(
        String(32),
    )

    message: Mapped[str] = mapped_column(
        Text,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )


class ToolJob(Base):
    """
    异步工具任务队列表。

    告警接入后不会直接执行所有外部操作，
    而是先创建 ToolJob，由 Worker 异步执行。

    例如：
    - LEDGER_WRITE
    - INCIDENT_UPSERT
    - NOTIFICATION_SEND
    """

    __tablename__ = "tool_jobs"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    alert_id: Mapped[int] = mapped_column(
        Integer,
        index=True,
    )

    incident_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        index=True,
    )

    kind: Mapped[str] = mapped_column(
        String(64),
        index=True,
    )

    # PENDING / RUNNING / SUCCESS / FAILED
    status: Mapped[str] = mapped_column(
        String(32),
        index=True,
    )

    attempts: Mapped[int] = mapped_column(
        Integer,
        default=0,
    )

    max_attempts: Mapped[int] = mapped_column(
        Integer,
        default=3,
    )

    # 最早允许执行的时间，用于延迟执行和失败重试退避
    run_after: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
        index=True,
    )

    last_error: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )


class DeadLetterRecord(Base):
    """
    死信记录表。

    当 ToolJob 多次执行失败并超过最大重试次数后，
    可以将失败任务写入 Dead Letter Queue。

    用于：
    - 人工排查
    - 故障恢复
    - 后续重新执行
    """

    __tablename__ = "dead_letter_records"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    # 非 Job 类型的失败记录可能没有 job_id
    job_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        index=True,
    )

    alert_id: Mapped[int] = mapped_column(
        Integer,
        index=True,
    )

    incident_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        index=True,
    )

    kind: Mapped[str] = mapped_column(
        String(64),
        index=True,
    )

    reason: Mapped[str] = mapped_column(
        Text,
    )

    payload: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )


class AgentRunTrace(Base):
    """
    Agent 执行轨迹表。

    用于保存 AI / Agent 对告警的完整研判过程。

    包括：
    - 原始告警
    - Agent 执行步骤
    - 检索到的知识
    - 最终分析结果

    主要用于：
    - 可观测性
    - 审计
    - 调试
    - AI 分析回放
    """

    __tablename__ = "agent_run_traces"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    alert_id: Mapped[int] = mapped_column(
        Integer,
        index=True,
    )

    incident_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        index=True,
    )

    severity: Mapped[str] = mapped_column(
        String(32),
        index=True,
    )

    alert_type: Mapped[str] = mapped_column(
        String(32),
        default="PROBLEM",
        index=True,
    )

    original_payload_json: Mapped[str] = mapped_column(
        Text,
        default="{}",
    )

    # 例如 [{"agent": "TriageAgent", ...}, {"agent": "ContextAgent", ...}]
    agent_steps_json: Mapped[str] = mapped_column(
        Text,
        default="[]",
    )

    retrieved_knowledge_json: Mapped[str] = mapped_column(
        Text,
        default="[]",
    )

    # 包含 summary / impact / rootCauseHint / runbookHint
    assessment_json: Mapped[str] = mapped_column(
        Text,
        default="{}",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )


class ToolAuditRecord(Base):
    """
    Tool 调用审计记录。

    用于记录系统调用外部工具时：
    - 调用了什么工具
    - 使用了什么策略
    - 是否允许调用
    - 最终执行状态
    - 调用参数
    - 失败原因

    主要用于安全审计和可追溯性。
    """

    __tablename__ = "tool_audit_records"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    job_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        index=True,
    )

    alert_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        index=True,
    )

    # 例如 notification / ledger / incident_api
    tool_name: Mapped[str] = mapped_column(
        String(64),
        index=True,
    )

    policy: Mapped[str] = mapped_column(
        String(128),
        default="",
    )

    allowed: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
    )

    status: Mapped[str] = mapped_column(
        String(32),
        index=True,
    )

    reason: Mapped[str] = mapped_column(
        Text,
        default="",
    )

    payload: Mapped[str] = mapped_column(
        Text,
        default="{}",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )


class KnowledgeChunk(Base):
    """
    RAG 知识分块表。

    原始知识文档被拆分成多个 Chunk 后，
    每个 Chunk 保存为一条 KnowledgeChunk。

    KnowledgeService 检索时，
    会使用这些 Chunk 进行相关性搜索。
    """

    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
    )

    # 例如 cpu-runbook.md
    source: Mapped[str] = mapped_column(
        String(256),
        index=True,
    )

    # 在原文档中的分块序号，从 0 开始
    source_index: Mapped[int] = mapped_column(
        Integer,
    )

    content: Mapped[str] = mapped_column(
        Text,
    )

    # JSON 字符串存储；尚未生成向量时为 None
    embedding_json: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    # 文档所属租户；"*" 表示全局共享。检索时先按租户过滤再召回（ABAC）。
    tenant_id: Mapped[str] = mapped_column(String(64), default="*", server_default="*", index=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=now,
    )
