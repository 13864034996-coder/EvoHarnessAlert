"""DeepSeek 接入：把 LoopContext 渲染成提示词，把模型的 JSON 输出解析成 Decision。

模型在这里只负责“提出下一步”。它输出的每个动作仍要经过 Harness 的白名单、预算、
证据和授权校验，所以模型出错的后果是动作被拒绝或任务失败，而不是越权。

密钥只从配置（仓库根目录 .env 的 DEEPSEEK_API_KEY）读取；异常信息只保留 HTTP 状态和
错误类型，不包含请求头、请求体或响应正文，避免密钥和业务数据进入日志。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from pydantic import ValidationError

from app.contracts.task import TaskKind
from app.orchestration.loop import Decision, LoopContext, ModelCall
from app.orchestration.prompts import system_prompt
from app.orchestration.tools import (
    CAPABILITY_PROFILES,
    EXECUTOR,
    R2_SAFETY_ALLOWLIST,
    ROLE_COORDINATOR,
    ROLE_REMEDIATION,
    ROLE_SAFETY,
    TOOL_DOCS,
    TOOL_REGISTRY,
    VERIFIER,
    AgentProfile,
)

# 文档 3.3 节的估算口径（元 / 百万 Token），实际以账单为准。
PRICE_CACHE_HIT = 0.2
PRICE_CACHE_MISS = 2.0
PRICE_OUTPUT = 3.0
MAX_RENDERED_OBSERVATIONS = 30


class ModelConfigError(RuntimeError):
    pass


class ModelCallError(RuntimeError):
    pass


# 格式错误时保留的原始回复长度：够看清结构问题，又不会把整份报告塞进 trace。
FORMAT_ERROR_EXCERPT_CHARS = 2000


class OutputFormatError(ValueError):
    """模型输出没通过格式校验。pos 是 JSON 语法错误的字符位置（其他错误为 None）。"""

    def __init__(self, message: str, pos: int | None = None):
        super().__init__(message)
        self.pos = pos


class ModelOutputError(RuntimeError):
    """模型输出在一次格式修复后仍不合法。calls 带出两次调用的明细，Harness 据此计费和留痕。"""

    def __init__(self, message: str, calls: tuple[ModelCall, ...] = ()):
        super().__init__(message)
        self.calls = calls


@dataclass(frozen=True)
class ModelReply:
    content: str
    input_tokens: int
    output_tokens: int
    cache_hit_tokens: int
    model: str
    finish_reason: str | None


@dataclass
class UsageMeter:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_hit_tokens: int = 0
    by_agent: dict[str, dict[str, int]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, agent: str, reply: ModelReply) -> None:
        with self._lock:
            self.calls += 1
            self.input_tokens += reply.input_tokens
            self.output_tokens += reply.output_tokens
            self.cache_hit_tokens += reply.cache_hit_tokens
            row = self.by_agent.setdefault(agent, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
            row["calls"] += 1
            row["input_tokens"] += reply.input_tokens
            row["output_tokens"] += reply.output_tokens

    @property
    def estimated_cost_cny(self) -> float:
        miss = max(self.input_tokens - self.cache_hit_tokens, 0)
        return (self.cache_hit_tokens * PRICE_CACHE_HIT + miss * PRICE_CACHE_MISS
                + self.output_tokens * PRICE_OUTPUT) / 1_000_000


class ChatModel(Protocol):
    def complete_json(self, messages: list[dict[str, str]], *, model: str, max_tokens: int,
                      temperature: float, agent: str) -> ModelReply: ...


class DeepSeekClient:
    """DeepSeek OpenAI 兼容接口：POST {base}/chat/completions，强制 JSON 输出。"""

    def __init__(self, settings=None, *, meter: UsageMeter | None = None, transport: httpx.BaseTransport | None = None):
        if settings is None:
            from app.core.config import Settings
            settings = Settings()
        key = settings.deepseek_api_key.get_secret_value()
        if not key:
            raise ModelConfigError("未配置 DEEPSEEK_API_KEY：请写入仓库根目录的 .env")
        self.settings = settings
        self.meter = meter or UsageMeter()
        self._http = httpx.Client(
            base_url=settings.deepseek_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=settings.deepseek_timeout_seconds,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def complete_json(self, messages: list[dict[str, str]], *, model: str, max_tokens: int,
                      temperature: float, agent: str) -> ModelReply:
        payload = {
            "model": model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": 0.8,
            "stream": False,
        }
        try:
            response = self._http.post("/chat/completions", json=payload)
        except httpx.HTTPError as exc:
            raise ModelCallError(f"DeepSeek 网络错误：{type(exc).__name__}") from None
        if response.status_code != 200:
            raise ModelCallError(f"DeepSeek HTTP {response.status_code}：{_safe_error(response)}")
        try:
            body = response.json()
            choice = body["choices"][0]
            usage = body.get("usage") or {}
            reply = ModelReply(
                content=choice["message"].get("content") or "",
                input_tokens=int(usage.get("prompt_tokens", 0)),
                output_tokens=int(usage.get("completion_tokens", 0)),
                cache_hit_tokens=int(usage.get("prompt_cache_hit_tokens", 0)),
                model=str(body.get("model", model)),
                finish_reason=choice.get("finish_reason"),
            )
        except (ValueError, KeyError, IndexError, TypeError):
            raise ModelCallError("DeepSeek 返回结构无法解析") from None
        self.meter.record(agent, reply)
        return reply


def _safe_error(response: httpx.Response) -> str:
    """只取错误类型和错误码，不回显响应正文。"""
    try:
        error = response.json().get("error") or {}
    except ValueError:
        return "非 JSON 响应"
    return f"{error.get('type', 'unknown')}/{error.get('code', '-')}"


# ---------------------------------------------------------------- 上下文渲染

def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def render_context(ctx: LoopContext, profile: AgentProfile) -> str:
    task, alert = ctx.task, ctx.alert
    sections = [
        "## 任务\n" + _json({
            "task_id": task.task_id, "kind": task.kind.value, "goal": task.goal, "priority": task.priority.value,
            "step": ctx.step, "remaining_budget": {
                "model_calls": ctx.remaining.model_calls, "tool_calls": ctx.remaining.tool_calls,
                "input_tokens": ctx.remaining.input_tokens, "output_tokens": ctx.remaining.output_tokens},
        }),
        "## 告警快照\n" + alert.model_dump_json(),
    ]

    tools = sorted(profile.allowed_tools)
    if tools:
        lines = []
        for name in tools:
            doc, spec = TOOL_DOCS[name], TOOL_REGISTRY[name]
            args = "; ".join(
                f"{a.name}{'' if a.required else '?'}: {a.description}" + (f"（取值：{'/'.join(a.enum)}）" if a.enum else "")
                for a in doc.args)
            lines.append(f"- {name} [{spec.risk_level.value}] {doc.description}。参数：{args or '无'}")
        sections.append("## 可用工具\n" + "\n".join(lines))
    else:
        sections.append("## 可用工具\n无（你不能调用任何工具）")

    if ctx.evidence:
        sections.append("## 已观察证据\n" + "\n".join(
            _json({"evidence_id": e.evidence_id, "kind": e.kind.value, "summary": e.summary, "attributes": e.attributes})
            for e in ctx.evidence))
    if ctx.observations:
        recent = ctx.observations[-MAX_RENDERED_OBSERVATIONS:]
        sections.append("## 工具调用结果（按时间顺序）\n" + "\n".join(
            _json({"tool": o.tool, "status": o.status.value, "error_code": o.error_code, "summary": o.summary,
                   "evidence_ids": [e.evidence_id for e in o.evidence]})
            for o in recent))
    if ctx.input_artifacts:
        sections.append("## 上游 Artifact（摘要交接，证据 ID 完整保留）\n" + "\n\n".join(
            artifact_summary(a) for a in ctx.input_artifacts))
    if ctx.incident_records:
        sections.append("## 本 Incident 的决策记录\n" + "\n".join(
            _json({"record_type": r.RECORD_TYPE, **r.model_dump(mode="json")}) for r in ctx.incident_records))

    constraints = _constraints(ctx, profile)
    if constraints:
        sections.append("## 编排约束（由系统强制执行）\n" + constraints)
    if ctx.repair_mode and ctx.feedback:
        sections.append("## 上一次提交被拒绝\n" + ctx.feedback +
                        "\n请修正后重新提交；本轮只能提交（发布 / 证据不足 / 升级人工），不能再调用工具。")
    sections.append("请输出 JSON。")
    return "\n\n".join(sections)


def _constraints(ctx: LoopContext, profile: AgentProfile) -> str:
    from app.orchestration.workflow import MAX_COORDINATOR_RUNS, MAX_PARALLEL, route

    if profile.role == ROLE_COORDINATOR:
        first, later = MAX_PARALLEL[ctx.alert.priority]
        lines = [f"- 首轮任务数上限 {first}，追加轮上限 {later}；整个 Incident 最多运行 {MAX_COORDINATOR_RUNS} 次 Coordinator（含规划）",
                 f"- 可用的专家能力（kind=evidence）：{sorted(c.value for c in CAPABILITY_PROFILES)}"]
        if ctx.task.kind is TaskKind.PLANNING:
            required = sorted(s.value for s in route(ctx.alert).required)
            lines.insert(0, f"- 本告警的必选 Skill：{required}")
        return "\n".join(lines)
    if profile.role == ROLE_REMEDIATION:
        executor = "; ".join(f"{t}[{TOOL_REGISTRY[t].risk_level.value}]" for t in sorted(EXECUTOR.allowed_tools))
        verify = "; ".join(f"{t}（数值字段：{', '.join(TOOL_DOCS[t].numeric_outputs) or '无'}）"
                           for t in sorted(VERIFIER.allowed_tools))
        args = "; ".join(f"{t}({', '.join(a.name for a in TOOL_DOCS[t].args)})" for t in sorted(EXECUTOR.allowed_tools))
        return (f"- 执行端支持的工具及风险等级：{executor}\n- 执行工具参数：{args}\n"
                f"- 恢复验证可用的只读工具：{verify}")
    if profile.role == ROLE_SAFETY:
        return f"- R2 白名单（只有这些 R2 动作可由 Safety 直接放行）：{sorted(R2_SAFETY_ALLOWLIST)}"
    return ""


# ---------------------------------------------------------------- 交接摘要

# 文档 8.6：单个 Artifact 摘要最多 800 Tokens。按 DeepSeek 官方口径（中文约 0.6 Token / 字、
# 英文约 0.3 Token / 字符），中英混排的证据摘要 1600 字符约 600-900 Tokens，取 1600 作为上限。
HANDOFF_SUMMARY_MAX_CHARS = 1600


def artifact_summary(artifact, max_chars: int = HANDOFF_SUMMARY_MAX_CHARS) -> str:
    """确定性的交接摘要。

    文档 10.3 的“不能压缩项”原样保留：证据 ID、假设 ID 与状态、反证、缺口。
    超出篇幅时只逐级截短陈述文字，任何 ID 都不会被丢弃。
    """
    def render(limit: int | None) -> str:
        def cut(text: str) -> str:
            if limit is None or len(text) <= limit:
                return text
            return text[:limit] + "…"

        lines = [f"[{artifact.artifact_id}] 来源={artifact.producer_agent} 类型={artifact.artifact_type} "
                 f"置信度={artifact.confidence:g}"]
        if artifact.facts:
            lines.append("事实：" + "；".join(f"{cut(f.statement)}{{{','.join(f.evidence_ids)}}}" for f in artifact.facts))
        for h in artifact.hypotheses:
            counter = f" 反证{{{','.join(cut(c) for c in h.counter_evidence)}}}" if h.counter_evidence else ""
            lines.append(f"假设 {h.id}[{h.status.value} {h.confidence:g}]：{cut(h.statement)} "
                         f"支持{{{','.join(h.supporting_evidence)}}}{counter}")
        if artifact.gaps:
            lines.append("缺口：" + "；".join(cut(g) for g in artifact.gaps))
        if artifact.next_task_proposals:
            lines.append("建议：" + "；".join(f"{p.capability.value}:{cut(p.goal)}" for p in artifact.next_task_proposals))
        lines.append("证据：" + ", ".join(f"{r.evidence_id}({r.kind.value})" for r in artifact.evidence_refs))
        return "\n".join(lines)

    text = ""
    for limit in (None, 60, 30, 12, 0):
        text = render(limit)
        if len(text) <= max_chars:
            break
    return text  # 只剩 ID 时也不再截断：ID 属于不能压缩项


# ---------------------------------------------------------------- Loop

def parse_decision(content: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise OutputFormatError(f"不是合法 JSON（{exc.msg}，位置 {exc.pos}）", pos=exc.pos) from None
    if not isinstance(data, dict) or not isinstance(data.get("actions"), list) or not data["actions"]:
        raise ValueError('顶层必须是 {"actions": [...]} 且 actions 非空')
    try:
        Decision.model_validate({"actions": data["actions"]})
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()[:4])
        raise ValueError(f"动作格式不合法：{details}") from None
    return data["actions"]


def balance_closing_brackets(content: str) -> str | None:
    """只修正结尾多余或错配的 } / ]：内容一字不改，只按括号栈重写结尾。

    第 7 轮 run-04：汇总报告内容完整，只是在结尾多写了一个 }，温度 0.1 下修复调用又原样重复。
    仅当错配位置之后全是 } / ] / 空白时才修正；其他错误（缺逗号、多出整段内容等）返回 None，交给模型修复。
    修正结果仍要经过动作格式、Artifact Schema 和证据校验，不会因此放松任何约束。
    """
    stack: list[str] = []
    in_string = escaped = False
    for i, ch in enumerate(content):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            expected = {"{": "}", "[": "]"}.get(stack[-1]) if stack else None
            if ch == expected:
                stack.pop()
                continue
            if content[i:].strip(" \t\r\n}]"):
                return None
            return content[:i] + "".join("}" if c == "{" else "]" for c in reversed(stack))
    if stack and not in_string:
        # 第 10 轮：结尾少写了最外层的 }（finish_reason=stop，不是截断），按括号栈补齐。
        return content.rstrip() + "".join("}" if c == "{" else "]" for c in reversed(stack))
    return None


class LLMAgentLoop:
    def __init__(self, client: ChatModel, profile: AgentProfile, *, model: str, temperature: float = 0.1,
                 max_output_cap: int = 4096):
        self.client = client
        self.profile = profile
        self.model = model
        self.temperature = temperature
        self.max_output_cap = max_output_cap

    def decide(self, ctx: LoopContext) -> Decision:
        messages = [
            {"role": "system", "content": system_prompt(self.profile, ctx.task.kind)},
            {"role": "user", "content": render_context(ctx, self.profile)},
        ]
        max_tokens = min(self.max_output_cap, max(ctx.remaining.output_tokens, 256))
        reply = self._call(messages, max_tokens)
        calls: list[ModelCall] = []
        try:
            actions = self._parse(reply)
            calls.append(_call_record(reply))
        except ValueError as exc:
            fixed = self._auto_fix(reply, exc)
            if fixed is not None:
                calls.append(_call_record(reply, error=exc, auto_fixed=True))
                return Decision(actions=fixed, input_tokens=reply.input_tokens,
                                output_tokens=reply.output_tokens, calls=tuple(calls))
            calls.append(_call_record(reply, error=exc))
            # 文档 15.3：模型 JSON 不合法只做 1 次格式修复。
            messages += [
                {"role": "assistant", "content": reply.content[:6000]},
                {"role": "user", "content": repair_message(exc, reply.content)},
            ]
            retry = self._call(messages, max_tokens)
            try:
                actions = self._parse(retry)
                calls.append(_call_record(retry, repair=True))
            except ValueError as again:
                # 修复回复同样先尝试确定性的括号修正（第 10 轮：修复回复多一个 }，原本可以修好）
                fixed = self._auto_fix(retry, again)
                if fixed is None:
                    calls.append(_call_record(retry, repair=True, error=again))
                    raise ModelOutputError(f"格式修复后仍不合法：{again}", tuple(calls)) from None
                calls.append(_call_record(retry, repair=True, error=again, auto_fixed=True))
                actions = fixed
        return Decision(actions=actions, input_tokens=sum(c.input_tokens for c in calls),
                        output_tokens=sum(c.output_tokens for c in calls), calls=tuple(calls))

    def _call(self, messages: list[dict[str, str]], max_tokens: int) -> ModelReply:
        return self.client.complete_json(messages, model=self.model, max_tokens=max_tokens,
                                         temperature=self.temperature, agent=self.profile.name)

    @staticmethod
    def _auto_fix(reply: ModelReply, exc: ValueError) -> list[dict[str, Any]] | None:
        if getattr(exc, "pos", None) is None or reply.finish_reason == "length":
            return None
        balanced = balance_closing_brackets(reply.content)
        if balanced is None:
            return None
        try:
            return parse_decision(balanced)
        except ValueError:
            return None

    @staticmethod
    def _parse(reply: ModelReply) -> list[dict[str, Any]]:
        if reply.finish_reason == "length":
            raise ValueError("输出被截断（超过 max_tokens），请精简内容")
        return parse_decision(reply.content)


ERROR_MARK = "⟦错误位置⟧"


def error_excerpt(content: str, pos: int | None, limit: int = FORMAT_ERROR_EXCERPT_CHARS) -> str:
    """格式错误时保留的原文：开头一段 + 错误位置前后一段，错误位置插入标记。

    只截开头会看不到错误：第 6 轮 run-08 的语法错误在约 3000 字符处，而旧逻辑只存前 2000 字符。
    """
    if pos is None or not 0 <= pos <= len(content):
        return content[:limit]
    marked = content[:pos] + ERROR_MARK + content[pos:]
    if len(marked) <= limit:
        return marked
    head_len, after = limit // 4, limit // 4
    start = max(pos - (limit - head_len - after), head_len)
    head = content[:head_len] + (f"…[省略 {start - head_len} 字符]…" if start > head_len else "")
    return head + content[start:pos] + ERROR_MARK + content[pos:pos + after]


def repair_message(exc: Exception, content: str) -> str:
    text = f"上一次输出无法通过格式校验：{exc}。"
    pos = getattr(exc, "pos", None)
    if pos is not None and 0 <= pos <= len(content):
        text += f"出错位置附近的原文（{ERROR_MARK} 处）：…{content[max(pos - 150, 0):pos]}{ERROR_MARK}{content[pos:pos + 50]}…。"
    return text + ("请修正后只输出一个符合格式的 JSON 对象；字符串内容里不要出现英文双引号，需要引用时用「」；"
                   "调用工具和发布成果不能出现在同一次输出里。")


def _call_record(reply: ModelReply, *, repair: bool = False, error: Exception | None = None,
                 auto_fixed: bool = False) -> ModelCall:
    return ModelCall(
        input_tokens=reply.input_tokens, output_tokens=reply.output_tokens, finish_reason=reply.finish_reason,
        format_repair=repair, format_error=str(error) if error is not None else None, auto_fixed=auto_fixed,
        content_excerpt=error_excerpt(reply.content, getattr(error, "pos", None)) if error is not None else None,
    )


def deepseek_loop_factory(client: ChatModel, settings=None, *, reasoner_roles: frozenset[str] = frozenset()):
    """给 IncidentOrchestrator.resolver 用。默认全部使用 deepseek-chat（JSON 输出稳定）；
    reasoner_roles 中的角色改用推理模型（文档：Coordinator / Safety / Code Analysis 可按需开启）。"""
    if settings is None:
        from app.core.config import Settings
        settings = Settings()

    def factory(task, profile: AgentProfile) -> LLMAgentLoop:
        model = settings.deepseek_reasoner_model if profile.role in reasoner_roles else settings.deepseek_model
        temperature = 0.0 if profile.role == ROLE_SAFETY else 0.1  # 文档 0 章：Safety 温度 0
        return LLMAgentLoop(client, profile, model=model, temperature=temperature)

    return factory


__all__ = [
    "DeepSeekClient",
    "LLMAgentLoop",
    "ModelCallError",
    "ModelConfigError",
    "ModelOutputError",
    "UsageMeter",
    "deepseek_loop_factory",
    "parse_decision",
    "artifact_summary",
    "render_context",
]
