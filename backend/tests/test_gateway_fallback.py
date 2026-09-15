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


if __name__ == "__main__":
    unittest.main()
