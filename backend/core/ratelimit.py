"""通用滑动窗口限流器（线程安全，进程内）。

用途：
- /v1/chat 每用户限流（主对话一次消耗 decider+ohmo(+mood) 多次 LLM 调用，
  是最烧钱的口子，此前无任何限制）；
- /v1/auth/login 每来源 IP 限流（在线猜 token 的成本兜底）。

设计：纯组件、无 I/O、时钟可注入（测试不 sleep）。重启丢计数可接受
（限流是成本护栏，不是安全边界——token 本身是 43 位随机）。
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable


class SlidingWindowRateLimiter:
    """每个 key 在 window_seconds 内最多 max_events 次；超了返回需等待的秒数。"""

    def __init__(self, max_events: int, window_seconds: float,
                 *, clock: Callable[[], float] = time.monotonic) -> None:
        if max_events < 1 or window_seconds <= 0:
            raise ValueError("max_events 必须 ≥1 且 window_seconds > 0")
        self._max = max_events
        self._window = window_seconds
        self._clock = clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> tuple[bool, float]:
        """记一次尝试。返回 (是否放行, 需等待秒数)；放行时秒数为 0。"""
        now = self._clock()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] >= self._window:
                q.popleft()
            if len(q) >= self._max:
                return False, round(self._window - (now - q[0]), 1)
            q.append(now)
            if len(self._hits) > 10_000:
                self._sweep(now)
            return True, 0.0

    def _sweep(self, now: float) -> None:
        """key 总量超阈值时回收已滑出窗口的空 key，防内存缓增。"""
        for k in [k for k, q in self._hits.items() if not q or now - q[-1] >= self._window]:
            self._hits.pop(k, None)

    def retry_after(self, key: str) -> float:
        """不记事件，只看还需等多久（0 = 可以放行）。"""
        now = self._clock()
        with self._lock:
            q = self._hits.get(key)
            if not q or len(q) < self._max:
                return 0.0
            return max(0.0, round(self._window - (now - q[0]), 1))
