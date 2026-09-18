"""轮次记忆与会话隔离测试（conversation_history + multi_user 接线）。"""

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


class ConversationHistoryTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_append_load_roundtrip(self) -> None:
        import conversation_history as ch

        home = self.root / "u1"
        ch.append(home, "conv-abc", "user", "我最喜欢的颜色是蓝色")
        ch.append(home, "conv-abc", "assistant", "蓝色挺好，安静又不冷淡")
        msgs = ch.load(home, "conv-abc")
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertEqual(msgs[0]["text"], "我最喜欢的颜色是蓝色")

    def test_keys_are_isolated_and_traversal_rejected(self) -> None:
        import conversation_history as ch

        home = self.root / "u2"
        ch.append(home, "conv-a", "user", "会话A的消息")
        ch.append(home, "conv-b", "user", "会话B的消息")
        self.assertEqual(ch.load(home, "conv-a")[0]["text"], "会话A的消息")
        self.assertEqual(ch.load(home, "conv-b")[0]["text"], "会话B的消息")
        # 路径穿越/非法 key：静默不落盘、读为空
        ch.append(home, "../../etc", "user", "坏消息")
        self.assertEqual(ch.load(home, "../../etc"), [])
        self.assertFalse((home / "conversations" / ".." / ".." / "etc.jsonl").exists())

    def test_load_caps_messages_and_chars(self) -> None:
        import conversation_history as ch

        home = self.root / "u3"
        for i in range(40):
            ch.append(home, "conv-c", "user", f"消息{i}")
        msgs = ch.load(home, "conv-c")
        self.assertEqual(len(msgs), ch._MAX_MESSAGES)
        self.assertEqual(msgs[-1]["text"], "消息39")
        long_msgs = ch.load(home, "conv-c", max_messages=1)
        self.assertLessEqual(len(long_msgs[0]["text"]), ch._MAX_CHARS_PER)

    def test_restore_payload_format(self) -> None:
        """OpenHarness restore_messages 格式：content 是文本块列表。"""
        import conversation_history as ch

        home = self.root / "u4"
        ch.append(home, "conv-d", "user", "你好")
        ch.append(home, "conv-d", "assistant", "嗨")
        payload = ch.restore_payload(home, "conv-d")
        self.assertEqual(
            payload,
            [
                {"role": "user", "content": [{"type": "text", "text": "你好"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "嗨"}]},
            ],
        )
        self.assertEqual(ch.restore_payload(home, None), [])
        self.assertEqual(ch.restore_payload(None, "conv-d"), [])

    def test_threadlocal_active(self) -> None:
        import conversation_history as ch

        ch.clear_active()
        self.assertEqual(ch.active(), (None, None))
        ch.set_active(self.root, "conv-x")
        self.assertEqual(ch.active(), (self.root, "conv-x"))
        ch.clear_active()
        self.assertEqual(ch.active(), (None, None))

    def test_remove_deletes_plaintext_file(self) -> None:
        """隐私回归：删除会话必须连明文历史文件一起删。"""
        import conversation_history as ch

        home = self.root / "u5"
        ch.append(home, "conv-del", "user", "掏心窝的话")
        self.assertTrue((home / "conversations" / "conv-del.jsonl").exists())
        ch.remove(home, "conv-del")
        self.assertFalse((home / "conversations" / "conv-del.jsonl").exists())
        ch.remove(home, "conv-del")  # 幂等
        ch.remove(home, None)  # 裸调用不炸

    def test_rotate_keeps_tail_and_bounded_size(self) -> None:
        """轮转回归：超过阈值后文件被原子截断，尾部消息仍可读。"""
        import conversation_history as ch

        home = self.root / "u6"
        for i in range(60):
            ch.append(home, "conv-big", "user", f"消息{i}_" + "x" * 100)
        msgs = ch.load(home, "conv-big", max_messages=10)
        self.assertEqual(len(msgs), 10)
        # 尾部内容正确（不是头部）
        self.assertIn("消息59", msgs[-1]["text"])


class _HistoryPeekGateway:
    """记录调用瞬间线程局部活跃会话的假网关。"""

    def __init__(self) -> None:
        self.seen_active: list[tuple[str, str | None]] = []

    def generate_reply(self, prompt, *, cont, user):
        import conversation_history as ch

        home, key = ch.active()
        self.seen_active.append((str(home), key))
        return True, "好的回复"


class ServiceConversationTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        # 决策 API 不可达 → 降级立即回复
        os.environ["DEEPSEEK_BASE_URL"] = "http://127.0.0.1:1"
        import mood as _mood

        cls._orig_update_async = _mood.update_async
        _mood.update_async = lambda *a, **k: None

    @classmethod
    def tearDownClass(cls) -> None:
        import mood as _mood

        _mood.update_async = cls._orig_update_async
        cls.tmp.cleanup()

    def test_conv_key_routes_history_and_switch_resets(self) -> None:
        import conversation_history as ch
        from multi_user import MultiUserChatService

        gw = _HistoryPeekGateway()
        svc = MultiUserChatService(api_key="sk-test", gateway=gw)
        u = users.create_user("hist-user")

        r1 = svc.chat(u, "第一条", conv_key="conv-1")
        self.assertTrue(r1["ok"], r1)
        # 生成时线程局部已指向该会话
        self.assertEqual(gw.seen_active[-1][1], "conv-1")
        # 轮次已落盘
        msgs = ch.load(u.home, "conv-1")
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertEqual(msgs[0]["text"], "第一条")

        # 同会话第二条：decider 上下文包含此前轮次
        svc.chat(u, "第二条", conv_key="conv-1")
        self.assertEqual(len(ch.load(u.home, "conv-1")), 4)

        # 换会话：新键无历史、不串旧内容
        r3 = svc.chat(u, "新会话第一条", conv_key="conv-2")
        self.assertTrue(r3["ok"], r3)
        self.assertEqual(gw.seen_active[-1][1], "conv-2")
        self.assertEqual(len(ch.load(u.home, "conv-2")), 2)
        self.assertEqual(ch.load(u.home, "conv-2")[0]["text"], "新会话第一条")

        # 无 conv_key 的裸调用：不写历史、活跃上下文为 None
        r4 = svc.chat(u, "裸调用")
        self.assertTrue(r4["ok"], r4)
        self.assertEqual(gw.seen_active[-1][1], None)
        self.assertEqual(len(ch.load(u.home, "conv-2")), 2)  # 未被裸调用污染


if __name__ == "__main__":
    unittest.main()
