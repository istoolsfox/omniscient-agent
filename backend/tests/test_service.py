"""多用户对话服务测试：假 ohmo + 不可达决策 API（验证降级与隔离）。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402


class MultiUserServiceTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"

        cls.ohmo = cls.root / "ohmo"
        cls.ohmo.write_text("#!/bin/sh\necho '模拟回复'\n", encoding="utf-8")
        cls.ohmo.chmod(0o755)
        os.environ["OHMO_BIN"] = str(cls.ohmo)
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        # 决策 API 不可达 → 自动降级为立即回复
        os.environ["DEEPSEEK_BASE_URL"] = "http://127.0.0.1:1"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_chat_isolated_per_user(self) -> None:
        from multi_user import MultiUserChatService

        svc = MultiUserChatService(api_key="sk-test")
        alice = users.create_user("alice")
        bob = users.create_user("bob")

        r1 = svc.chat(alice, "你好")
        r2 = svc.chat(bob, "你好")
        self.assertTrue(r1["ok"], r1)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r1["reply"], "模拟回复")

        alice_log = users.read_session_log(alice)
        bob_log = users.read_session_log(bob)
        self.assertEqual([r["role"] for r in alice_log], ["user", "assistant"])
        self.assertEqual([r["role"] for r in bob_log], ["user", "assistant"])
        self.assertNotEqual(str(alice.home), str(bob.home))

    def test_evolution_failure_keeps_watermark(self) -> None:
        from evolution import run_evolution_cycle

        alice = users.create_user("alice2")
        users.append_session_log(alice, "user", "我平时喜欢爬山")
        users.append_session_log(alice, "assistant", "记住了")
        # 本机没有 OpenHarness，子进程会返回 ok=False → 水位线不应推进
        summary = run_evolution_cycle(alice)
        self.assertEqual(summary["status"], "failed", summary)
        from evolution import _watermark

        self.assertEqual(_watermark(alice), 0)


if __name__ == "__main__":
    unittest.main()
