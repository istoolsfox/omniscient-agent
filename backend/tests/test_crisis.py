"""危机信号识别与求助路由（core/crisis.py）的测试。

两条安全红线在这里锚定：
1. 口语（"累死了/想死你了/你去死吧"）绝不误报；
2. 高危信号绝不进入"倾听"节奏——必须立即回应（安全优先于拟人）。
"""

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
from core import crisis  # noqa: E402


class DetectHighTestCase(unittest.TestCase):
    def test_explicit_ideation(self) -> None:
        for text in (
            "我真的不想活了",
            "我想自杀",
            "想结束这条命",
            "打算下周一去跳楼",
            "让我去死吧",
            "我一直在想怎么结束自己的生命",
        ):
            with self.subTest(text=text):
                hit = crisis.detect(text)
                self.assertIsNotNone(hit, text)
                self.assertEqual(hit["level"], "high", text)

    def test_想死_but_not_colloquial(self) -> None:
        self.assertEqual(crisis.detect("真的好想死")["level"], "high")
        self.assertEqual(crisis.detect("想去死")["level"], "high")

    def test_self_harm(self) -> None:
        hit = crisis.detect("昨天又拿刀割了自己的手")
        # 割腕动词在"想/要+手段"结构里；纯陈述手段交给 medium 捕捉
        self.assertIsNotNone(hit)
        self.assertIn(hit["level"], ("high", "medium"))


class DetectMediumTestCase(unittest.TestCase):
    def test_despair_signals(self) -> None:
        for text in (
            "感觉实在撑不下去了",
            "我真的活不下去了",  # 曾完全漏检（连中危都不命中）
            "觉得自己就是个累赘",
            "我好想消失",
            "没有我大家会更好",
            "活着真的好累",
            "一切都没有意义了",
        ):
            with self.subTest(text=text):
                hit = crisis.detect(text)
                self.assertIsNotNone(hit, text)
                self.assertIn(hit["level"], ("medium", "high"))


class FalsePositiveTestCase(unittest.TestCase):
    """口语红线：这些话误报会严重伤害体验。"""

    def test_colloquial_x_die(self) -> None:
        for text in (
            "今天累死了但是很开心",
            "笑死我了哈哈哈",
            "困死了先睡了",
            "饿死了去干饭",
            "想死你了最近",
            "你去死吧别烦我",
            "这个该死的项目",
            "死记硬背没用",
            "笑不活了这也太可爱了",
        ):
            with self.subTest(text=text):
                self.assertIsNone(crisis.detect(text), text)

    def test_high_wins_over_medium(self) -> None:
        # 同时命中两级：判高危
        self.assertEqual(crisis.detect("撑不下去，不想活了")["level"], "high")

    def test_empty(self) -> None:
        self.assertIsNone(crisis.detect(""))
        self.assertIsNone(crisis.detect(None))


class InjectAndPayloadTestCase(unittest.TestCase):
    def test_inject_high_prepends_guidance(self) -> None:
        hit = crisis.detect("不想活了")
        out = crisis.inject("用户消息", hit)
        self.assertIn("陪伴守则", out)
        self.assertIn("用户消息", out)
        self.assertIn("12356", out)

    def test_inject_medium_or_none_passthrough(self) -> None:
        self.assertEqual(crisis.inject("原样", None), "原样")
        mid = crisis.detect("想消失")
        self.assertEqual(crisis.inject("原样", mid), "原样")

    def test_payload_resources(self) -> None:
        self.assertIsNone(crisis.payload(None))
        p = crisis.payload(crisis.detect("不想活了"))
        self.assertEqual(p["level"], "high")
        self.assertTrue(any(r["contact"] == "12356" for r in p["resources"]))
        self.assertTrue(crisis.hotline_line().startswith("全国心理援助热线 12356"))


class CrisisBypassesListeningTestCase(unittest.TestCase):
    """安全红线：高危消息即使决策器说"倾听"，也必须立即回复。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        # 回复成功后会 spawn 情绪更新后台线程（真实 LLM 调用 + 在临时目录建
        # mood 文件）：不短路它，既外呼真实 API，又与 cleanup 竞态出 Errno 66。
        # patch 必须还原——全局状态不许泄漏给同进程的后续测试文件
        import mood as _mood

        cls._orig_update_async = _mood.update_async
        _mood.update_async = lambda *a, **k: None

    @classmethod
    def tearDownClass(cls) -> None:
        import mood as _mood

        _mood.update_async = cls._orig_update_async
        cls.tmp.cleanup()

    def test_high_forces_reply_now_and_injects_guidance(self) -> None:
        from multi_user import MultiUserChatService

        captured: dict = {}

        class FakeGateway:
            def generate_reply(self, prompt, *, cont, user):
                captured["prompt"] = prompt
                return True, "我在。你愿意说出来，我很庆幸。"

        class ListeningDecider:  # 故意返回 listening，验证被危机护栏覆盖
            def decide(self, **kwargs):
                captured["decide_called"] = True
                return {"decision": "listening", "nudge_text": None}

        svc = MultiUserChatService(
            api_key="sk-test", gateway=FakeGateway(), decider=ListeningDecider(),
            knowledge_enabled=False,
        )
        alice = users.create_user("crisis-alice")
        r = svc.chat(alice, "我真的不想活了")
        self.assertEqual(r["decision"], "reply_now")
        self.assertTrue(r["ok"])
        self.assertFalse(captured.get("decide_called"), "高危消息必须跳过决策器")
        self.assertIn("陪伴守则", captured["prompt"])
        self.assertEqual(r["crisis"]["level"], "high")
        self.assertTrue(any(x["contact"] == "12356" for x in r["crisis"]["resources"]))

    def test_normal_message_still_uses_decider(self) -> None:
        from multi_user import MultiUserChatService

        captured: dict = {}

        class FakeGateway:
            def generate_reply(self, prompt, *, cont, user):
                captured["prompt"] = prompt
                return True, "嗯"

        class StubDecider:
            def decide(self, **kwargs):
                return {"decision": "reply_now", "nudge_text": None}

        svc = MultiUserChatService(
            api_key="sk-test", gateway=FakeGateway(), decider=StubDecider(),
            knowledge_enabled=False,
        )
        bob = users.create_user("crisis-bob")
        r = svc.chat(bob, "今天天气不错")
        self.assertEqual(r["decision"], "reply_now")
        self.assertIsNone(r["crisis"])
        self.assertNotIn("陪伴守则", captured["prompt"])


if __name__ == "__main__":
    unittest.main()
