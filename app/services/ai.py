from __future__ import annotations

import json  # JSON 编解码
import logging
import re
from typing import Iterable  # 可迭代对象

import httpx  # HTTP 客户端

from app.core.config import Settings  # 全局配置
from app.schemas.dtos import AiMessage  # 对话消息 DTO

logger = logging.getLogger(__name__)

_SAFE_PROVIDER_ERROR_CODES = {
    "bad_request", "billing_hard_limit_reached", "context_length_exceeded",
    "content_policy_violation", "insufficient_quota", "invalid_api_key",
    "invalid_json", "invalid_parameter", "invalid_request", "invalid_request_error",
    "invalid_type", "invalid_value", "missing_required_parameter", "model_not_found",
    "organization_suspended", "permission_denied", "rate_limit_exceeded",
    "request_too_large", "server_error", "unknown_parameter", "unsupported_endpoint",
    "unsupported_parameter", "unsupported_request", "unsupported_value",
}
_SAFE_PROVIDER_ERROR_TYPES = {
    "api_error", "authentication_error", "insufficient_quota", "invalid_request_error",
    "not_found_error", "permission_error", "rate_limit_error", "server_error",
}
_SAFE_PROVIDER_PARAMS = {
    "input", "instructions", "max_output_tokens", "max_tokens", "metadata", "model",
    "messages", "previous_response_id", "reasoning", "response_format", "store", "stream",
    "temperature", "text", "tool_choice", "tools", "top_p",
}


def _classify_provider_message(message: object) -> tuple[str | None, str | None]:
    """Map common validation wording to fixed labels and canonical parameter names."""
    if not isinstance(message, str):
        return None, None
    normalized = message.lower()
    param = next((name for name in _SAFE_PROVIDER_PARAMS
                  if re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", normalized)), None)
    if any(phrase in normalized for phrase in ("unknown parameter", "unsupported parameter",
            "unrecognized parameter", "unknown field", "unrecognized field", "extra fields not permitted")):
        return "unsupported_or_unknown_parameter", param
    if "required" in normalized and ("parameter" in normalized or "field" in normalized):
        return "missing_required_parameter", param
    if "model" in normalized and any(phrase in normalized for phrase in
            ("not found", "does not exist", "unavailable", "not supported")):
        return "model_unavailable_or_unsupported", "model"
    if "invalid" in normalized and any(word in normalized for word in
            ("parameter", "field", "request", "value", "body")):
        return "invalid_request_parameter_or_body", param
    return None, None


def _safe_provider_error_details(response: httpx.Response) -> dict[str, object]:
    """Extract only known provider error identifiers; never retain body text."""
    details: dict[str, object] = {"http_status": response.status_code}
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return details
    if not isinstance(payload, dict):
        return details
    error = payload.get("error")
    if not isinstance(error, dict):
        return details
    code = error.get("code")
    if isinstance(code, str) and code in _SAFE_PROVIDER_ERROR_CODES:
        details["provider_code"] = code
    error_type = error.get("type")
    if isinstance(error_type, str) and error_type in _SAFE_PROVIDER_ERROR_TYPES:
        details["provider_error_type"] = error_type
    param = error.get("param")
    if isinstance(param, str) and param in _SAFE_PROVIDER_PARAMS:
        details["provider_param"] = param
    error_class, message_param = _classify_provider_message(error.get("message"))
    if error_class:
        details["provider_error_class"] = error_class
    if "provider_param" not in details and message_param:
        details["provider_param"] = message_param
    return details


def _log_provider_http_error(response: httpx.Response, operation: str) -> None:
    details = _safe_provider_error_details(response)
    logger.warning(
        "Responses API request failed; operation=%s status=%s provider_error_type=%s code=%s param=%s class=%s",
        operation, details["http_status"], details.get("provider_error_type"),
        details.get("provider_code"), details.get("provider_param"), details.get("provider_error_class"),
    )


def _responses_input(messages: list[AiMessage]) -> list[dict[str, object]]:
    items = [{"role": message.role, "content": [{"type": "input_text", "text": message.content}]}
             for message in messages]
    if items and all(item["role"] == "assistant" for item in items):
        # The runtime supplies an assistant draft; relay Responses endpoints commonly
        # require a user input, so frame that draft as the content to respond to.
        return [
            {"role": "system", "content": [{"type": "input_text", "text":
                "You are EvoHarnessAlert's on-call assistant. Give a concise, cautious response "
                "based only on the supplied draft. Do not claim an incident is verified."}]},
            {"role": "user", "content": [{"type": "input_text", "text":
                "Turn this prepared response draft into a helpful reply:\n\n" +
                "\n\n".join(message.content for message in messages)}]},
        ]
    return items


class PromptTemplates:
    @staticmethod
    def alert_assessment(payload: str) -> list[AiMessage]:
        # 告警研判的固定提示模板：要求模型只返回 JSON 判断题干字段
        return [AiMessage(role="system", content="你是 EvoHarnessAlert 告警助手。只返回 JSON，字段包含 summary、impact、rootCauseHint、runbookHint。"), AiMessage(role="user", content=payload)]


class AiClient:
    # AI 客户端：按配置 provider 分发到 ollama / openai / mock
    def __init__(self, settings: Settings): self.settings = settings
    def complete(self, messages: list[AiMessage]) -> str:
        provider = self.settings.ai_provider.lower()  # 取 provider 并转小写
        if provider == "ollama": return self._ollama(messages)  # 本地 Ollama
        if provider == "openai": return self._openai(messages)  # 远程 OpenAI 兼容
        return self._mock(messages)  # 测试用 mock
    async def stream(self, messages: list[AiMessage]):
        # 流式输出：对完整回复按 chunk 切分后逐个产出
        for chunk in split_text(self.complete(messages), 24): yield chunk
    def _ollama(self, messages: list[AiMessage]) -> str:
        # 调用本地 Ollama 的 /api/chat 接口
        response = httpx.post(f"{self.settings.ollama_base_url}/api/chat", json={"model": self.settings.ollama_model, "messages": [m.model_dump() for m in messages], "stream": False}, timeout=60); response.raise_for_status(); return response.json()["message"]["content"]
    def _openai(self, messages: list[AiMessage]) -> str:
        headers = {**self.settings.openai_extra_headers, "Authorization": f"Bearer {self.settings.openai_api_key}"}
        base = self.settings.openai_base_url.rstrip("/")
        if self.settings.openai_wire_api == "responses":
            if self.settings.openai_responses_stream:
                return self._responses_stream(messages, base, headers)
            response = httpx.post(
                f"{base}/responses", headers=headers,
                json={"model": self.settings.openai_model, "input": _responses_input(messages),
                      "max_output_tokens": self.settings.ai_max_tokens, "stream": False, "store": False},
                timeout=60, trust_env=self.settings.ai_trust_env,
            )
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                _log_provider_http_error(response, "non_stream")
                raise
            data = response.json()
            if data.get("status") != "completed":
                logger.warning("Responses API incomplete; status=%s keys=%s", data.get("status"), sorted(data.keys()))
                raise ValueError("Responses API response did not complete")
            text = "".join(part.get("text", "") for item in data.get("output", [])
                           if item.get("type") == "message" for part in item.get("content", [])
                           if part.get("type") == "output_text")
            if not text.strip():
                output_types = sorted({str(item.get("type")) for item in data.get("output", []) if isinstance(item, dict)})
                logger.warning("Responses API had no output_text; output_types=%s", output_types)
                raise ValueError("Responses API returned no output text")
            return text
        # 调用 OpenAI 兼容的 /chat/completions 接口（可指向 Moonshot/Kimi 等）
        response = httpx.post(f"{self.settings.openai_base_url}/chat/completions", headers={"Authorization": f"Bearer {self.settings.openai_api_key}"}, json={"model": self.settings.openai_model, "messages": [m.model_dump() for m in messages], "temperature": self.settings.ai_temperature, "max_tokens": self.settings.ai_max_tokens}, timeout=60); response.raise_for_status(); return response.json()["choices"][0]["message"]["content"]
    def _responses_stream(self, messages, base, headers) -> str:
        chunks = []
        with httpx.Client(timeout=60, trust_env=self.settings.ai_trust_env) as client:
            with client.stream("POST", f"{base}/responses", headers=headers, json={
                "model": self.settings.openai_model,
                "input": _responses_input(messages),
                "max_output_tokens": self.settings.ai_max_tokens, "stream": True, "store": False,
            }) as response:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError:
                    _log_provider_http_error(response, "stream")
                    raise
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        event = json.loads(raw)
                    except (ValueError, TypeError):
                        logger.warning("Responses API emitted an invalid SSE event")
                        raise ValueError("Invalid Responses API stream event") from None
                    kind = event.get("type")
                    if kind == "response.output_text.delta":
                        chunks.append(event.get("delta", ""))
                    elif kind in {"response.failed", "response.incomplete", "error"}:
                        error = event.get("error")
                        code = error.get("code") if isinstance(error, dict) else None
                        safe_code = code if isinstance(code, str) and all(c.isalnum() or c in "_.-" for c in code) and len(code) <= 80 else None
                        logger.warning("Responses API stream failed; type=%s code=%s status=%s",
                            kind, safe_code, event.get("response", {}).get("status") if isinstance(event.get("response"), dict) else None)
                        raise ValueError("Responses API stream failed or was incomplete")
                    elif kind == "response.completed":
                        text = "".join(chunks)
                        if not text.strip():
                            raise ValueError("Model stream returned empty text")
                        return text
        raise ValueError("Model stream ended without completion")

    def _mock(self, messages: list[AiMessage]) -> str:
        # mock 模式：不调模型，返回固定 JSON 研判占位
        return json.dumps({"summary": "告警已完成基础研判", "impact": "请结合指标和日志确认影响范围", "rootCauseHint": "优先检查最近发布、依赖状态和资源水位", "runbookHint": "先止血，再定位；必要时升级给值班负责人"}, ensure_ascii=False)


def split_text(text: str, size: int) -> Iterable[str]:
    # 按固定长度切分文本，用于模拟流式输出
    for index in range(0, len(text), size): yield text[index:index + size]
