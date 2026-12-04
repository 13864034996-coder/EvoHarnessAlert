from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class AlertSkill:
    # 一个告警技能的元数据画像
    name: str
    description: str
    path: Path           # SKILL.md 文件路径
    workflow: list[str]
    alert_types: list[str]
    status: str          # 健康状态（READY/WARN/FAIL）
    issues: list[str]


class AlertSkillRegistry:
    # 技术技能注册表：扫描 skills/ 目录并校验每个 SKILL.md 的完整性
    def __init__(self, root: Path | None = None):
        self.root = root or Path(__file__).resolve().parents[2] / "skills"  # 默认技能根目录

    def list_skills(self) -> list[AlertSkill]:
        # 列出所有技能（按目录名排序）
        return [self._load(path) for path in sorted(self.root.glob("*/SKILL.md"))]

    def status_items(self) -> list[dict[str, Any]]:
        # 输出所有技能的状态摘要（供接口展示）
        return [
            {
                "name": item.name,
                "status": item.status,
                "description": item.description,
                "workflow": item.workflow,
                "alertTypes": item.alert_types,
                "issues": item.issues,
                "path": str(item.path),
            }
            for item in self.list_skills()
        ]

    def _load(self, path: Path) -> AlertSkill:
        issues: list[str] = []
        text = path.read_text(encoding="utf-8")  # 读取 SKILL.md
        metadata = _front_matter(text)  # 解析 front matter
        if metadata is None:  # 无 front matter 则置空并记录
            metadata = {}
            issues.append("缺少 front matter")

        name = str(metadata.get("name") or path.parent.name).strip()
        description = str(metadata.get("description") or "运维告警处理技能").strip()
        workflow = _as_str_list(metadata.get("workflow"))
        alert_types = [item.upper() for item in _as_str_list(metadata.get("alert_types") or metadata.get("alertTypes"))]

        if not metadata.get("name"):
            issues.append("缺少 name")
        if name != path.parent.name:
            issues.append("目录名和 Skill name 不一致")
        if not metadata.get("description"):  # 缺 description
            issues.append("缺少 description")
        if not workflow:
            issues.append("缺少 workflow")
        if not alert_types:  # 缺 alert_types
            issues.append("缺少 alert_types")
        if "不得泄露" not in text and "脱敏" not in text and "敏感" not in text:
            issues.append("缺少安全边界说明")

        status = "READY"  # 默认就绪
        if any(issue in issues for issue in ["缺少 front matter", "缺少 name", "缺少 workflow"]):  # 关键项缺失判 FAIL
            status = "FAIL"
        elif issues:  # 有非关键问题判 WARN
            status = "WARN"

        return AlertSkill(
            name=name,
            description=description,
            path=path,
            workflow=workflow,
            alert_types=alert_types,
            status=status,
            issues=issues,
        )


def _front_matter(text: str) -> dict[str, Any] | None:
    # 解析 SKILL.md 开头的 --- 分隔的 front matter，失败返回 None
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":  # 首行必须是 ---
        return None
    try:
        end = next(index for index, line in enumerate(lines[1:], start=1) if line.strip() == "---")
    except StopIteration:
        return None
    return _parse_simple_yaml(lines[1:end])


def _parse_simple_yaml(lines: list[str]) -> dict[str, Any]:
    # 极简 YAML 解析：支持顶层标量值和 - 列表项
    data: dict[str, Any] = {}
    current_key: str | None = None
    for raw in lines:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.startswith("  - ") and current_key:
            data.setdefault(current_key, []).append(raw.split("-", 1)[1].strip())
            continue
        if ":" in raw:
            key, value = raw.split(":", 1)
            current_key = key.strip()
            value = value.strip()
            data[current_key] = [] if value == "" else value.strip("\"'")
    return data


def _as_str_list(value: Any) -> list[str]:
    # 把字符串或列表统一转成字符串列表
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [item.strip() for item in value.split(",") if item.strip()]
    return []


class AlertSkillLibrary:
    # 技能库工具入口
    @staticmethod
    def status_items() -> list[dict[str, Any]]:
        return AlertSkillRegistry().status_items()