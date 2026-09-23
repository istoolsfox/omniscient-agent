"""有上限的后台任务派发器——线程每事件 spawn 的统一闸门。

mood 更新 / 沉淀 / 学科权重自适应 / 游戏洞察都是"每事件起一个 daemon
线程"的最佳努力增强任务，彼此独立、无队列。突发流量下线程数不可控
（每条还可能挂 30s+ 的 LLM 调用），这里是全进程共享的并发上限：

- 超上限的任务**直接丢弃**（这些任务天然可丢：mood/权重/洞察是彩蛋，
  沉淀有计数水位线，下一轮触发会补上），绝不排队阻塞调用方；
- 返回是否受理，调用方可记日志（增强任务失败不影响主链路的既有约定）。

上限默认 16：单机 1.6G 内存的部署形态下，16 个并发 LLM 线程已是
上游配额与内存的现实边界，再多的排队只会推迟失败。
"""

from __future__ import annotations

import threading

from config import getenv

_lock = threading.Lock()
_active = 0
_MAX = 0  # 0 = 未初始化


def _max_workers() -> int:
    global _MAX
    if _MAX <= 0:
        try:
            _MAX = max(1, int(getenv("BACKGROUND_TASK_MAX_THREADS", "16")))
        except ValueError:
            _MAX = 16
    return _MAX


def spawn(target, args=(), *, name: str = "bgtask") -> bool:
    """有受理上限的后台线程派发。返回 False = 当前并发已满/线程启动失败，任务被丢弃。"""
    global _active
    with _lock:
        if _active >= _max_workers():
            return False
        _active += 1

    def _wrap() -> None:
        global _active
        try:
            target(*args)
        finally:
            with _lock:
                _active -= 1

    try:
        threading.Thread(target=_wrap, daemon=True, name=name).start()
    except RuntimeError:
        # 线程资源耗尽（恰是闸门最该生效的时刻）：归还槽位，不泄漏
        with _lock:
            _active -= 1
        return False
    return True


def active_count() -> int:
    with _lock:
        return _active
