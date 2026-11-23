"""Agent Runtime：只负责把 Harness 批准的工具调用执行出来，返回 Observation。

Runtime 不理解业务流程，不修改 Task / Incident 状态，不做任务级重试。
本阶段只有 ReplayRuntime：用冻结样例代替真实工具，供离线回放和测试使用。
"""

from __future__ import annotations

import json
import threading
from typing import Any, Callable, Protocol

from app.contracts.common import RiskLevel
from app.contracts.observation import Observation, ObservationStatus, RuntimeMeta
from app.contracts.replay import AmbiguousFrozenResponse, ReplayFixture
from app.orchestration.tools import TOOL_REGISTRY


class Runtime(Protocol):
    def execute(self, tool: str, args: dict[str, Any]) -> Observation: ...


class ReplayRuntime:
    """按冻结样例返回工具结果。

    即使 Harness 放行了写工具，这里也会拒绝：评测环境禁止写操作
    （文档 quality_gates.harness_eval.write_tools_enabled_in_eval=false），双重防线。
    """

    def __init__(self, fixture: ReplayFixture):
        self.fixture = fixture
        self.executed: list[tuple[str, dict[str, Any]]] = []

    def execute(self, tool: str, args: dict[str, Any]) -> Observation:
        self.executed.append((tool, dict(args)))

        spec = TOOL_REGISTRY.get(tool)
        if spec is None or spec.risk_level is not RiskLevel.R0:
            return _failure(tool, ObservationStatus.DENIED, "REPLAY_WRITE_FORBIDDEN", "回放环境禁止执行非只读工具")

        try:
            observation = self.fixture.lookup(tool, args)
        except AmbiguousFrozenResponse as exc:
            return _failure(tool, ObservationStatus.ERROR, "AMBIGUOUS_FROZEN_RESPONSE", str(exc))
        if observation is None:
            return _failure(tool, ObservationStatus.ERROR, "NO_FROZEN_RESPONSE", f"样例中没有 {tool} {args} 的冻结返回")
        return observation


ActionHandler = Callable[[dict[str, Any]], Observation]


class ActionRuntime:
    """读工具交给 reads；写工具交给注册的处理器（生产中对接 Remediation MCP）。

    Runtime 自身也做幂等：写调用必须带 idempotency_key 参数，同一个 key 重复调用直接返回
    第一次的结果；同一个 key 换了参数视为错误，避免“批准的是 A、执行的是 B”。
    授权不在这里判断——那是 Harness 和编排层的事；这里只保证同一动作最多执行一次。
    """

    def __init__(self, reads: Runtime, handlers: dict[str, ActionHandler]):
        self.reads = reads
        self.handlers = dict(handlers)
        self._done: dict[tuple[str, str], tuple[str, Observation]] = {}
        self._lock = threading.Lock()

    def execute(self, tool: str, args: dict[str, Any]) -> Observation:
        spec = TOOL_REGISTRY.get(tool)
        if spec is None:
            return _failure(tool, ObservationStatus.DENIED, "UNKNOWN_TOOL", f"未注册的工具 {tool}")
        if spec.risk_level is RiskLevel.R0:
            return self.reads.execute(tool, args)

        handler = self.handlers.get(tool)
        key = args.get("idempotency_key")
        if handler is None:
            return _failure(tool, ObservationStatus.DENIED, "NO_ACTION_HANDLER", f"{tool} 没有可用的执行端")
        if not key:
            return _failure(tool, ObservationStatus.DENIED, "MISSING_IDEMPOTENCY_KEY", "写操作必须携带 idempotency_key")

        fingerprint = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        with self._lock:
            done = self._done.get((tool, key))
            if done is not None:
                if done[0] != fingerprint:
                    return _failure(tool, ObservationStatus.ERROR, "IDEMPOTENCY_KEY_REUSED",
                                    "同一个幂等键被用于不同参数")
                return done[1]
            obs = handler(args)
            if obs.status is ObservationStatus.SUCCESS:
                self._done[(tool, key)] = (fingerprint, obs)
            return obs


def _failure(tool: str, status: ObservationStatus, code: str, summary: str) -> Observation:
    return Observation(
        tool=tool,
        status=status,
        summary=summary[:1000],
        error_code=code,
        runtime_meta=RuntimeMeta(duration_ms=0),
    )
