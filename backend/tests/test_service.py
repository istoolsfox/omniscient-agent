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

    def test_session_cache_eviction(self) -> None:
        """回归：会话缓存超上限时淘汰空闲会话，防止内存无限增长。"""
        from multi_user import MultiUserChatService

        svc = MultiUserChatService(api_key="sk-test")
        for i in range(svc.MAX_SESSIONS + 10):
            svc._session(f"u{i}")
        self.assertLessEqual(len(svc._sessions), svc.MAX_SESSIONS)
        # 最近使用的会话仍在
        self.assertIn(f"u{svc.MAX_SESSIONS + 9}", svc._sessions)

    def test_evolution_failure_keeps_watermark(self) -> None:
        import evolution

        alice = users.create_user("alice2")
        users.append_session_log(alice, "user", "我平时喜欢爬山")
        users.append_session_log(alice, "assistant", "记住了")
        # 强制提炼失败（不依赖本机是否装了 OpenHarness），水位线不应推进
        original = evolution.extract_memories
        evolution.extract_memories = lambda u, m: {
            "ok": False, "count": 0, "skipped": False, "reason": "forced failure",
        }
        try:
            summary = evolution.run_evolution_cycle(alice)
        finally:
            evolution.extract_memories = original
        self.assertEqual(summary["status"], "failed", summary)
        from evolution import _watermark

        self.assertEqual(_watermark(alice), 0)

    def test_evolution_success_advances_watermark_monotonically(self) -> None:
        """成功后水位线只前进不回退（提炼期间新消息追加时不重复提炼旧窗口）。"""
        import evolution

        alice = users.create_user("alice3")
        users.append_session_log(alice, "user", "第一条")
        # 提炼"期间"又来了一条新消息 → 第二次加锁时行数比快照多
        original_extract = evolution.extract_memories
        original_watermark = evolution._watermark

        def fake_extract(u, m):
            users.append_session_log(u, "user", "提炼期间新来的")
            return {"ok": True, "count": 1, "skipped": False, "reason": ""}

        evolution.extract_memories = fake_extract
        try:
            summary = evolution.run_evolution_cycle(alice)
        finally:
            evolution.extract_memories = original_extract
            evolution._watermark = original_watermark
        self.assertEqual(summary["status"], "ok", summary)
        self.assertEqual(evolution._watermark(alice), 2)  # 快照 1 + 提炼期间新增 1


if __name__ == "__main__":
    unittest.main()
