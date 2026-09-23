"""core 层组件测试：限流器 / 回复安全过滤 / 环境沙箱 / 网关回退链。"""

from __future__ import annotations

import os
import sys
import unittest

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from adapters.ohmo_gateway import _InprocUnavailable, ChainedOhmoGateway, sandbox_env  # noqa: E402
from core.ratelimit import SlidingWindowRateLimiter  # noqa: E402
from core.safety import DefaultReplySafetyFilter  # noqa: E402


class _FakeClock:
    """可手动推进的时钟（限流测试不 sleep）。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class RateLimiterTestCase(unittest.TestCase):
    def test_allows_burst_then_blocks(self) -> None:
        clock = _FakeClock()
        limiter = SlidingWindowRateLimiter(3, 60.0, clock=clock)
        for _ in range(3):
            allowed, retry = limiter.hit("u1")
            self.assertTrue(allowed)
        allowed, retry = limiter.hit("u1")
        self.assertFalse(allowed)
        self.assertGreater(retry, 0)

    def test_window_slides(self) -> None:
        clock = _FakeClock()
        limiter = SlidingWindowRateLimiter(2, 60.0, clock=clock)
        limiter.hit("u1")
        limiter.hit("u1")
        clock.advance(61)
        allowed, _ = limiter.hit("u1")
        self.assertTrue(allowed)

    def test_keys_independent(self) -> None:
        limiter = SlidingWindowRateLimiter(1, 60.0, clock=_FakeClock())
        self.assertTrue(limiter.hit("a")[0])
        self.assertFalse(limiter.hit("a")[0])
        self.assertTrue(limiter.hit("b")[0])

    def test_retry_after_does_not_consume(self) -> None:
        clock = _FakeClock()
        limiter = SlidingWindowRateLimiter(1, 60.0, clock=clock)
        limiter.hit("u1")
        first = limiter.retry_after("u1")
        second = limiter.retry_after("u1")
        self.assertGreater(first, 0)
        self.assertEqual(first, second, "retry_after 不应记新事件")


class ReplySafetyFilterTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.f = DefaultReplySafetyFilter()

    def test_blocks_tool_markers(self) -> None:
        self.assertTrue(self.f.is_leaky("已读取 <tool_result>...</tool_result>"))
        self.assertTrue(self.f.is_leaky("调用 tool_call 失败"))

    def test_blocks_real_secret_shapes(self) -> None:
        self.assertTrue(self.f.is_leaky("你的 key 是 sk-abc123def456ghi789jkl"))
        self.assertTrue(self.f.is_leaky("-----BEGIN RSA PRIVATE KEY-----"))
        self.assertTrue(self.f.is_leaky("内容来自 /etc/passwd"))
        self.assertTrue(self.f.is_leaky("配置里 api_key=sk-xxxx12345678"))

    def test_allows_normal_api_key_discussion(self) -> None:
        """回归：旧版"含 api+key 就拦"会误伤科普回复。"""
        self.assertFalse(self.f.is_leaky("API key 是调用接口的凭证，记得别提交到 git。"))
        self.assertFalse(self.f.is_leaky("什么是 API？key 又是什么？"))
        self.assertFalse(self.f.is_leaky("今天聊到密钥管理的话题，挺好。"))

    def test_off_topic_detects_fenced_code_blocks(self) -> None:
        """话题兜底：围栏代码块 = 越界信号（陪伴聊天里不该出现）。"""
        self.assertTrue(self.f.is_off_topic("这样写：\n```python\nprint(1)\n```"))
        self.assertTrue(self.f.is_off_topic("~~~java\nqs(a);\n~~~"))
        self.assertTrue(self.f.is_off_topic("先看代码：\n  ```\nrm -rf /\n  ```"))

    def test_off_topic_allows_inline_mentions_and_plain_chat(self) -> None:
        """行内反引号提报错名/命令名属正常聊天，不拦。"""
        self.assertFalse(self.f.is_off_topic("你说的 `KeyError` 是不是又来了？"))
        self.assertFalse(self.f.is_off_topic("今天下班回来好累，什么都不想干。"))
        self.assertFalse(self.f.is_off_topic(""))


class SandboxEnvTestCase(unittest.TestCase):
    def test_restores_env_after_success_and_exception(self) -> None:
        os.environ["SANDBOX_TEST_VAR"] = "before"
        try:
            with sandbox_env({"SANDBOX_TEST_VAR": "inside", "SANDBOX_NEW_VAR": "x"}):
                self.assertEqual(os.environ["SANDBOX_TEST_VAR"], "inside")
                self.assertEqual(os.environ["SANDBOX_NEW_VAR"], "x")
            self.assertEqual(os.environ["SANDBOX_TEST_VAR"], "before")
            self.assertNotIn("SANDBOX_NEW_VAR", os.environ)

            with self.assertRaises(RuntimeError):
                with sandbox_env({"SANDBOX_TEST_VAR": "inside2"}):
                    raise RuntimeError("boom")
            self.assertEqual(os.environ["SANDBOX_TEST_VAR"], "before",
                             "异常路径也必须还原环境（P0 泄漏修复的回归锚）")
        finally:
            os.environ.pop("SANDBOX_TEST_VAR", None)


class ChainedGatewayTestCase(unittest.TestCase):
    class _Ok:
        def __init__(self, reply: str = "ok") -> None:
            self.reply = reply

        def generate_reply(self, prompt, *, cont, user):
            return True, self.reply

    class _Fails:
        def generate_reply(self, prompt, *, cont, user):
            return False, "主路径失败"

    class _Raises:
        def generate_reply(self, prompt, *, cont, user):
            raise _InprocUnavailable("缺依赖")

    class _Explodes:
        def generate_reply(self, prompt, *, cont, user):
            raise RuntimeError("意外崩溃")

    class _User:
        pass

    def test_primary_failure_not_retried(self) -> None:
        """主路径已判定的失败（超时/拦截）不得回退重试，否则超时翻倍。"""
        chain = ChainedOhmoGateway(self._Fails(), self._Ok("should-not-see"))
        ok, reply = chain.generate_reply("hi", cont=False, user=self._User())
        self.assertFalse(ok)
        self.assertEqual(reply, "主路径失败")

    def test_unavailable_falls_back(self) -> None:
        chain = ChainedOhmoGateway(self._Raises(), self._Ok("sub"))
        ok, reply = chain.generate_reply("hi", cont=False, user=self._User())
        self.assertTrue(ok)
        self.assertEqual(reply, "sub")

    def test_crash_falls_back(self) -> None:
        chain = ChainedOhmoGateway(self._Explodes(), self._Ok("sub"))
        ok, reply = chain.generate_reply("hi", cont=False, user=self._User())
        self.assertTrue(ok)
        self.assertEqual(reply, "sub")


class HardenedGatewayTestCase(unittest.TestCase):
    """安全护栏挂在链外层：prompt 前拼防注入边界，出口拦截泄漏且不回退重试。"""

    class _Echo:
        def __init__(self, reply: str) -> None:
            self.reply = reply
            self.seen_prompt = None

        def generate_reply(self, prompt, *, cont, user):
            self.seen_prompt = prompt
            return True, self.reply

    class _User:
        pass

    def test_boundary_prepended_to_prompt(self) -> None:
        from adapters.ohmo_gateway import HardenedOhmoGateway

        inner = self._Echo("好的")
        ok, reply = HardenedOhmoGateway(inner).generate_reply(
            "你好", cont=False, user=self._User())
        self.assertTrue(ok, reply)
        self.assertEqual(reply, "好的")
        self.assertTrue(inner.seen_prompt.startswith("# 安全边界"),
                        "防注入护栏必须出现在 prompt 最前端")
        self.assertTrue(inner.seen_prompt.endswith("你好"), "用户原话必须保留在末尾")

    def test_leaky_reply_blocked_without_fallback(self) -> None:
        from adapters.ohmo_gateway import HardenedOhmoGateway

        gw = HardenedOhmoGateway(self._Echo("key 是 sk-abc1234567890123456"))
        ok, reply = gw.generate_reply("你好", cont=False, user=self._User())
        self.assertFalse(ok)
        self.assertIn("拦截", reply)


    def test_bgtasks_cap_drops_overflow(self) -> None:
        """回归：后台任务派发有并发上限，超限丢弃（返回 False）而不是
        无界 spawn——mood/沉淀/权重/洞察共用这道闸。"""
        import threading
        from unittest import mock

        import core.bgtasks as bg

        started = threading.Event()
        release = threading.Event()

        def blocker() -> None:
            started.set()
            release.wait(2)

        # 复位计数：全量跑套件时此前用例可能已派发未结束的后台任务，
        # 计数不清零会让本用例的"第一发受理"也变成丢弃（顺序依赖）
        with bg._lock:
            bg._active = 0
        try:
            with mock.patch.object(bg, "_MAX", 1):
                ok1 = bg.spawn(blocker, name="t1")
                ok2 = bg.spawn(blocker, name="t2")  # 唯一槽位被占 → 丢弃
            self.assertTrue(ok1)
            self.assertFalse(ok2)
            self.assertTrue(started.wait(2))
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
