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
        # 聊天成功路径会后台更新情绪（LLM 调用）：自带 stub，不依赖别的
        # 测试文件泄漏的 patch（还原纪律见 docs/CODE_PRINCIPLES.md §六）
        import mood as _mood

        cls._orig_update_async = _mood.update_async
        _mood.update_async = lambda *a, **k: None

    @classmethod
    def tearDownClass(cls) -> None:
        import mood as _mood

        _mood.update_async = cls._orig_update_async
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

    def test_long_generation_compresses_think_delay(self) -> None:
        """真实生成已让用户等了 ≥REAL_THINK_SKIP_SECS：拟人思考延迟被压缩，不再叠加。

        回复长度足够让 think_delay_ms 自然超过 THINK_CAP_AFTER_WAIT_MS，
        以此证明压缩逻辑（而非自然值）生效。
        依赖倒置的直接收益：注入假网关即可模拟慢生成，不用 patch 模块属性。
        """
        import time as _t

        import multi_user as mu
        from multi_user import MultiUserChatService

        class SlowGateway:
            def generate_reply(self, prompt, *, cont, user):
                _t.sleep(0.2)
                return True, "这是一条足够长的回复。" * 12

        svc = MultiUserChatService(api_key="sk-test", gateway=SlowGateway())
        alice = users.create_user("alice-fast")
        real_skip = mu.REAL_THINK_SKIP_SECS
        mu.REAL_THINK_SKIP_SECS = 0.05
        try:
            r = svc.chat(alice, "你好呀")
        finally:
            mu.REAL_THINK_SKIP_SECS = real_skip
        self.assertTrue(r["ok"], r)
        self.assertLessEqual(r["think_ms"], mu.THINK_CAP_AFTER_WAIT_MS)

    def test_pending_cap_no_nameerror(self) -> None:
        """回归：倾诉模式第二条消息起 pending 非空，_cap_pending 必须正常工作
        （曾是 @staticmethod 却引用 self，一调用就 NameError → 聊天接口 502）。"""
        import multi_user as mu
        from multi_user import MultiUserChatService

        svc = MultiUserChatService(api_key="sk-test")
        capped = svc._cap_pending(list(range(mu.MAX_PENDING + 5)))
        self.assertEqual(len(capped), mu.MAX_PENDING)
        self.assertEqual(capped[0], 5)

    def test_conv_key_to_none_resets_context(self) -> None:
        """回归：会话键变成 None（PG 降级）必须清空上一会话的决策上下文——
        旧版只在 conv_key 非空方向重置，降级后的裸调用带着上一会话内容
        （跨会话串味的降级残余路径）。"""
        from multi_user import MultiUserChatService

        svc = MultiUserChatService(api_key="sk-test")
        alice = users.create_user("alice-degrade")
        # 会话 A：积累 recent（user + assistant 各一条）
        self.assertTrue(svc.chat(alice, "会话A的第一句", conv_key="conv-a")["ok"])
        # PG 抖动 → conv_key=None：同一用户降级裸调用，recent 必须被清空
        self.assertTrue(svc.chat(alice, "降级后的裸调用")["ok"])
        with svc._session("alice-degrade") as sess:
            # 只含裸调用这一轮（旧版不清空会留下会话 A 的 4 条）
            self.assertEqual(
                [m["content"] for m in sess.recent],
                ["降级后的裸调用", "模拟回复"],
            )
            self.assertIsNone(sess.conv_key)

    def test_session_cache_eviction(self) -> None:
        """回归：会话缓存超上限时淘汰空闲会话，防止内存无限增长。"""
        from multi_user import MultiUserChatService

        svc = MultiUserChatService(api_key="sk-test")
        for i in range(svc.MAX_SESSIONS + 10):
            with svc._session(f"u{i}"):
                pass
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
        """成功后水位线推进到提炼时的快照末尾，且单调不回退。"""
        import evolution

        alice = users.create_user("alice3")
        users.append_session_log(alice, "user", "第一条")
        original_extract = evolution.extract_memories

        def fake_extract(u, m):
            return {"ok": True, "count": 1, "skipped": False, "reason": ""}

        evolution.extract_memories = fake_extract
        try:
            summary = evolution.run_evolution_cycle(alice)
        finally:
            evolution.extract_memories = original_extract
        self.assertEqual(summary["status"], "ok", summary)
        self.assertEqual(evolution._watermark(alice), 1)  # 快照行数，而非重读行数

    def test_evolution_does_not_skip_messages_added_during_extract(self) -> None:
        """回归：提炼期间新追加的消息绝不能被水位线误标为已处理（否则永久丢失）。"""
        import evolution

        alice = users.create_user("alice4")
        users.append_session_log(alice, "user", "第一条")
        original_extract = evolution.extract_memories

        extracted_batches: list[list[str]] = []

        def fake_extract(u, m):
            extracted_batches.append(list(m))
            # 模拟：第一轮提炼进行中，用户又发了一条消息
            if len(extracted_batches) == 1:
                users.append_session_log(u, "user", "提炼期间新来的")
            return {"ok": True, "count": 1, "skipped": False, "reason": ""}

        evolution.extract_memories = fake_extract
        try:
            first = evolution.run_evolution_cycle(alice)
            second = evolution.run_evolution_cycle(alice)
        finally:
            evolution.extract_memories = original_extract
        self.assertEqual(first["status"], "ok")
        self.assertEqual(second["status"], "ok", "提炼期间新增的消息必须在下一轮被提炼")
        self.assertEqual(extracted_batches[0], ["第一条"])
        self.assertIn("提炼期间新来的", extracted_batches[1])
        self.assertEqual(evolution._watermark(alice), 2)


if __name__ == "__main__":
    unittest.main()
