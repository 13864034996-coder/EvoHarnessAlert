"""证据卡片：Runtime 执行工具后产出，Artifact 通过 evidence_id 引用。"""

from __future__ import annotations

from pydantic import Field

from app.contracts.common import ContractModel, EvidenceKind

# evidence_id 只允许小写字母、数字、下划线和连字符，便于在日志、Prompt 和 SQL 中安全引用。
EVIDENCE_ID_PATTERN = r"^[a-z][a-z0-9_\-]{2,63}$"


class EvidenceRecord(ContractModel):
    """一条已归一化的证据。

    原始日志、完整 Trace、完整代码不进入这里，只保留摘要和外部引用；
    需要细节时凭 evidence_id 调用受限工具展开。
    """

    evidence_id: str = Field(pattern=EVIDENCE_ID_PATTERN)
    kind: EvidenceKind
    summary: str = Field(min_length=1, max_length=500)
    source_ref: str = Field(min_length=1, description="外部原始数据引用，例如 log://... trace://...")
    # 可选的结构化要点（计数、分位数、文件行号等），供后续压缩和报告使用。
    attributes: dict[str, str | int | float | bool | list[str]] = Field(default_factory=dict)


class EvidenceRef(ContractModel):
    """Artifact 中对证据的引用：只带 id 和类型，不复制正文。"""

    evidence_id: str = Field(pattern=EVIDENCE_ID_PATTERN)
    kind: EvidenceKind
