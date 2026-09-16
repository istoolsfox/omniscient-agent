"""网关链路测试：主路径的任何崩溃（含 SystemExit）都必须被链式兜底接住。

回归背景：OpenHarness 对未配置 provider 的沙箱抛 SystemExit(1)（不是 Exception
子类），ChainedOhmoGateway 曾漏接 → 直接炸成 HTTP 500（2026-09-15 E2E 发现）。
"""

from __future__ import annotations

import sys
import unittest


class _BoomGateway:
    """主路径模拟器：以指定异常类型崩溃。"""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def generate_reply(self, prompt, *, cont, user):
        raise self._exc


class _OkGateway:
    def __init__(self) -> None:
        self.calls = 0

    def generate_reply(self, prompt, *, cont, user):
        self.calls += 1
        return True, "备用回复"


class ChainedGatewayFallbackTestCase(unittest.TestCase):
    def _chained(self, exc: BaseException):
        from adapters.ohmo_gateway import ChainedOhmoGateway

        fallback = _OkGateway()
        return ChainedOhmoGateway(primary=_BoomGateway(exc), fallback=fallback), fallback

    def test_systemexit_falls_back(self) -> None:
        chained, fallback = self._chained(SystemExit(1))
        ok, reply = chained.generate_reply("hi", cont=False, user=None)
        self.assertTrue(ok)
        self.assertEqual(reply, "备用回复")
        self.assertEqual(fallback.calls, 1)

    def test_runtime_error_falls_back(self) -> None:
        chained, fallback = self._chained(RuntimeError("provider missing"))
        ok, reply = chained.generate_reply("hi", cont=False, user=None)
        self.assertTrue(ok)
        self.assertEqual(fallback.calls, 1)

    def test_keyboardinterrupt_does_not_fall_back(self) -> None:
        """Ctrl+C 属用户意图，不该被吞掉转备用路径（BaseException 但非 SystemExit 语义）。"""
        chained, fallback = self._chained(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            chained.generate_reply("hi", cont=False, user=None)
        self.assertEqual(fallback.calls, 0)


class _RecordingGateway:
    """记录收到的 prompt 并按预设返回。"""

    def __init__(self, reply: str, ok: bool = True) -> None:
        self.reply = reply
        self.ok = ok
        self.prompts: list[str] = []

    def generate_reply(self, prompt, *, cont, user):
        self.prompts.append(prompt)
        return self.ok, self.reply


class HardenedGatewayTestCase(unittest.TestCase):
    def _hardened(self, inner):
        from adapters.ohmo_gateway import HardenedOhmoGateway

        return HardenedOhmoGateway(inner)

    def test_prepends_boundary_header(self) -> None:
        inner = _RecordingGateway("嗯，我在听。")
        ok, reply = self._hardened(inner).generate_reply("你好", cont=False, user=None)
        self.assertTrue(ok)
        self.assertEqual(reply, "嗯，我在听。")
        self.assertTrue(inner.prompts[0].startswith("# 安全边界"))

    def test_code_block_reply_replaced_with_companion_refusal(self) -> None:
        """话题兜底：回复带围栏代码块 → 替换为陪伴式拒答，且视为成功回复。"""
        inner = _RecordingGateway("这样写：\n```python\nprint('hi')\n```")
        ok, reply = self._hardened(inner).generate_reply("帮我写代码", cont=False, user=None)
        self.assertTrue(ok, "拒答是一次正常回复，不该被当成失败重排队")
        self.assertNotIn("print", reply)
        self.assertIn("陪你聊天", reply)

    def test_leaky_reply_still_blocked(self) -> None:
        inner = _RecordingGateway("你的 key 是 sk-abc123def456ghi789")
        ok, reply = self._hardened(inner).generate_reply("hi", cont=False, user=None)
        self.assertFalse(ok)
        self.assertIn("拦截", reply)


if __name__ == "__main__":
    unittest.main()
