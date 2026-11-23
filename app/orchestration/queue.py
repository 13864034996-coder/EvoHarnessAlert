"""Redis 优先级任务队列与租约。

设计（对应文档 15 章、16.2.1）：
- 四条就绪队列 ready:P0..P3，各是一个 ZSET，score = 入队毫秒时间戳，同级 FIFO；
  优先级靠“按 P0->P3 顺序扫描”保证，而不是把优先级编码进同一个 score，
  避免数值编码导致优先级交叉（规格对照文档第 5 条）。
- 认领 = 弹出队首 + 递增 fencing token + SET NX PX 写租约，在一个 Lua 脚本里原子完成，
  所以并发认领时同一任务只会被一个 Worker 拿到。
- 续租 / 释放都要求 “worker_id|fence” 完全匹配，旧 Worker 无法续租或删除新 Worker 的租约。
- Redis 只保存 task_id、租约和计数器；任务内容和状态在 MySQL。Redis 丢失后由
  RecoveryJob 按 MySQL 的 READY 任务重建队列。

所有 key 带 {orch} hash tag，Redis Cluster 下也会落在同一个 slot，Lua 脚本可以跨 key 操作。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

import redis

from app.contracts.common import Severity

PRIORITY_ORDER = (Severity.P0, Severity.P1, Severity.P2, Severity.P3)

# 文档 15.2：10 个 Worker 中 P0 保留 5、P1 2、P2 2、P3 1。
# 每类槽位都从 P0 开始扫描，因此空闲槽位会先借给 P0；
# P3 只能用 P3 槽位，P0 最多可以用满 10 个。
SLOT_PRIORITIES: dict[Severity, tuple[Severity, ...]] = {
    Severity.P0: (Severity.P0,),
    Severity.P1: (Severity.P0, Severity.P1),
    Severity.P2: (Severity.P0, Severity.P1, Severity.P2),
    Severity.P3: (Severity.P0, Severity.P1, Severity.P2, Severity.P3),
}

_CLAIM = """
-- KEYS[1]=fence 计数器，KEYS[2..]=按优先级排好序的就绪队列
-- ARGV[1]=worker_id，ARGV[2]=租约毫秒，ARGV[3]=租约 key 前缀
for i = 2, #KEYS do
  while true do
    local head = redis.call('ZRANGE', KEYS[i], 0, 0)
    if #head == 0 then break end
    local task_id = head[1]
    redis.call('ZREM', KEYS[i], task_id)
    local fence = redis.call('INCR', KEYS[1])
    local ok = redis.call('SET', ARGV[3] .. task_id, ARGV[1] .. '|' .. fence, 'NX', 'PX', ARGV[2])
    if ok then
      return {task_id, tostring(fence), KEYS[i]}
    end
    -- 租约仍被持有说明这是一条陈旧的队列项：丢弃并继续扫描，MySQL 是事实源。
  end
end
return false
"""

_RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class QueueClaim:
    task_id: str
    worker_id: str
    fence: int
    queue: str

    @property
    def lease_value(self) -> str:
        return f"{self.worker_id}|{self.fence}"


class RedisTaskQueue:
    def __init__(self, client: redis.Redis, *, prefix: str = "evoharness:{orch}"):
        if "{" not in prefix:
            raise ValueError("prefix 必须包含 hash tag，例如 evoharness:{orch}")
        self.r = client
        self.prefix = prefix
        self._claim = client.register_script(_CLAIM)
        self._renew = client.register_script(_RENEW)
        self._release = client.register_script(_RELEASE)

    # ------------------------------------------------------------ key

    def ready_key(self, priority: Severity) -> str:
        return f"{self.prefix}:ready:{priority.value}"

    def lease_key(self, task_id: str) -> str:
        return f"{self.prefix}:lease:{task_id}"

    @property
    def fence_key(self) -> str:
        return f"{self.prefix}:fence"

    # ------------------------------------------------------------ 队列

    def enqueue(self, task_id: str, priority: Severity, enqueued_at_ms: int) -> bool:
        """入队；已在队列中则保持原分数（NX），重复入队不会把任务挤到队尾。"""
        return bool(self.r.zadd(self.ready_key(priority), {task_id: enqueued_at_ms}, nx=True))

    def claim(self, worker_id: str, priorities: Iterable[Severity], lease_ms: int) -> QueueClaim | None:
        keys = [self.fence_key] + [self.ready_key(p) for p in priorities]
        result = self._claim(keys=keys, args=[worker_id, lease_ms, f"{self.prefix}:lease:"])
        if not result:
            return None
        task_id, fence, queue = (_text(x) for x in result)
        return QueueClaim(task_id=task_id, worker_id=worker_id, fence=int(fence), queue=queue)

    def renew(self, claim: QueueClaim, lease_ms: int) -> bool:
        return bool(self._renew(keys=[self.lease_key(claim.task_id)], args=[claim.lease_value, lease_ms]))

    def release(self, claim: QueueClaim) -> bool:
        return bool(self._release(keys=[self.lease_key(claim.task_id)], args=[claim.lease_value]))

    def lease_holder(self, task_id: str) -> str | None:
        value = self.r.get(self.lease_key(task_id))
        return _text(value) if value is not None else None

    def next_fence(self) -> int:
        """恢复任务接管过期租约时也要拿一个新的 fencing token。"""
        return int(self.r.incr(self.fence_key))

    def queued_ids(self) -> set[str]:
        ids: set[str] = set()
        for p in PRIORITY_ORDER:
            ids.update(_text(x) for x in self.r.zrange(self.ready_key(p), 0, -1))
        return ids

    def depth(self) -> dict[str, int]:
        return {p.value: int(self.r.zcard(self.ready_key(p))) for p in PRIORITY_ORDER}


class MemoryTaskQueue:
    """单进程测试替身：语义与 RedisTaskQueue 相同，租约按注入的时钟过期。

    只用于测试 Worker / RecoveryJob 的流程逻辑；并发原子性必须在真实 Redis 上验证。
    """

    def __init__(self, clock):
        import threading

        self.clock = clock
        self._lock = threading.Lock()
        self._ready: dict[Severity, dict[str, int]] = {p: {} for p in PRIORITY_ORDER}
        self._leases: dict[str, tuple[str, object]] = {}  # task_id -> (lease_value, expires_at)
        self._fence = 0

    def _live(self, task_id: str) -> str | None:
        lease = self._leases.get(task_id)
        if lease is None or lease[1] <= self.clock():
            self._leases.pop(task_id, None)
            return None
        return lease[0]

    def enqueue(self, task_id: str, priority: Severity, enqueued_at_ms: int) -> bool:
        with self._lock:
            if task_id in self._ready[priority]:
                return False
            self._ready[priority][task_id] = enqueued_at_ms
            return True

    def claim(self, worker_id: str, priorities: Iterable[Severity], lease_ms: int) -> QueueClaim | None:
        from datetime import timedelta

        with self._lock:
            for p in priorities:
                queue = self._ready[p]
                while queue:
                    task_id = min(queue, key=lambda t: (queue[t], t))
                    del queue[task_id]
                    self._fence += 1
                    if self._live(task_id) is None:
                        claim = QueueClaim(task_id, worker_id, self._fence, f"ready:{p.value}")
                        self._leases[task_id] = (claim.lease_value, self.clock() + timedelta(milliseconds=lease_ms))
                        return claim
        return None

    def renew(self, claim: QueueClaim, lease_ms: int) -> bool:
        from datetime import timedelta

        with self._lock:
            if self._live(claim.task_id) != claim.lease_value:
                return False
            self._leases[claim.task_id] = (claim.lease_value, self.clock() + timedelta(milliseconds=lease_ms))
            return True

    def release(self, claim: QueueClaim) -> bool:
        with self._lock:
            if self._live(claim.task_id) != claim.lease_value:
                return False
            del self._leases[claim.task_id]
            return True

    def lease_holder(self, task_id: str) -> str | None:
        with self._lock:
            return self._live(task_id)

    def next_fence(self) -> int:
        with self._lock:
            self._fence += 1
            return self._fence

    def queued_ids(self) -> set[str]:
        with self._lock:
            return {t for q in self._ready.values() for t in q}

    def flush(self) -> None:
        """模拟 Redis 数据丢失。"""
        with self._lock:
            for q in self._ready.values():
                q.clear()
            self._leases.clear()


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)
