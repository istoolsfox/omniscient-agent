"""事件型主动关怀（user_events）+ 每日心情报到（daily_mood）的测试。

纯函数部分（事件校验/到点挑选/低落连击）不依赖 PG；
SQL 落库部分探测 TEST_DATABASE_URL，不可达时跳过（与 test_conversations 同策略）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402
from daily_mood import is_low_streak, preset_of  # noqa: E402
from user_events import pick_due, sanitize_event  # noqa: E402

TEST_DSN = os.environ.get("TEST_DATABASE_URL", "postgresql://jintunda@localhost:5432/ohmo_test")


def _pg_available() -> bool:
    if not os.environ.get("DATABASE_URL") and not TEST_DSN:
        return False
    try:
        import psycopg

        with psycopg.connect(TEST_DSN, connect_timeout=2):
            return True
    except Exception:
        return False


class SanitizeEventTestCase(unittest.TestCase):
    """LLM 产出的事件硬校验：幻觉日期/超长文本绝不入库。"""

    def setUp(self) -> None:
        self.today = date(2026, 9, 15)

    def test_valid_event(self) -> None:
        got = sanitize_event({"text": "面试", "date": "2026-09-20"}, self.today)
        self.assertEqual(got, {"text": "面试", "date": "2026-09-20"})

    def test_rejects_past_and_far_future(self) -> None:
        self.assertIsNone(sanitize_event({"text": "面试", "date": "2026-09-14"}, self.today))
        self.assertIsNone(sanitize_event({"text": "面试", "date": "2099-01-01"}, self.today))

    def test_rejects_bad_shape(self) -> None:
        self.assertIsNone(sanitize_event(None, self.today))
        self.assertIsNone(sanitize_event("面试", self.today))
        self.assertIsNone(sanitize_event({"text": "", "date": "2026-09-20"}, self.today))
        self.assertIsNone(sanitize_event({"text": "x" * 80, "date": "2026-09-20"}, self.today))
        self.assertIsNone(sanitize_event({"text": "多\n行", "date": "2026-09-20"}, self.today))
        self.assertIsNone(sanitize_event({"text": "面试", "date": "下周三"}, self.today))


class PickDuePureTestCase(unittest.TestCase):
    """无 PG 时 pick_due 必须静默返回 None（事件关怀是增强项）。"""

    def test_none_user_or_no_pool(self) -> None:
        self.assertIsNone(pick_due(None, datetime(2026, 9, 15, 10, 0)))
        if not _pg_available():
            self.assertIsNone(pick_due("alice", datetime(2026, 9, 15, 10, 0)))


class DailyMoodPureTestCase(unittest.TestCase):
    def test_preset_keys(self) -> None:
        self.assertIsNotNone(preset_of("great"))
        self.assertIsNone(preset_of("unknown"))

    def test_low_streak_requires_n_negative(self) -> None:
        low = {"valence": -0.7}
        high = {"valence": 0.5}
        self.assertTrue(is_low_streak([low, low, low]))
        self.assertFalse(is_low_streak([low, low]))
        self.assertFalse(is_low_streak([low, high, low]))
        # 恰好在阈值上（-0.1）算负效价
        self.assertTrue(is_low_streak([{"valence": -0.1}] * 3))


class ProactiveEventReminderTestCase(unittest.TestCase):
    """事件提醒端到端：monkeypatch 掉 PG 数据层，调度逻辑真实跑。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_event_reminder_end_to_end(self) -> None:
        import proactive
        import user_events

        heidi = users.create_user("heidi")
        now = datetime(2026, 9, 15, 10, 0)  # 白天，不在任何时间窗
        fake_gen = lambda *a, **k: (True, "今天面试，放轻松，你准备得比你以为的好。")  # noqa: E731

        originals = (user_events.pick_due, user_events.mark_reminded)
        marked: list[tuple[str, int, str]] = []

        def fake_pick(uid, n):  # noqa: ANN001
            assert uid == "heidi"
            return (42, "day", "面试")

        def fake_mark(uid, eid, kind):  # noqa: ANN001
            marked.append((uid, eid, kind))

        user_events.pick_due = fake_pick
        user_events.mark_reminded = fake_mark
        try:
            result = proactive.run_cycle_for_user(
                heidi.home, api_key="sk-test", now=now, generate=fake_gen, user_id="heidi"
            )
        finally:
            user_events.pick_due, user_events.mark_reminded = originals

        self.assertIsNotNone(result)
        self.assertEqual(result["trigger"], "event_reminder")
        self.assertIn("面试", result["content"])
        self.assertEqual(marked, [("heidi", 42, "day")])
        # 窗口键带事件 id：同天第二个事件不会被当成重复消费
        state = proactive._load_state(heidi.home)
        self.assertIn("event_reminder:42", state.sent_windows)

    def test_event_fallback_template_mentions_event(self) -> None:
        import proactive
        import user_events

        ivan = users.create_user("ivan")
        now = datetime(2026, 9, 15, 21, 0)  # 20 点后 → 前一晚提醒档
        originals = (user_events.pick_due, user_events.mark_reminded)
        user_events.pick_due = lambda uid, n: (7, "eve", "搬家")
        user_events.mark_reminded = lambda *a: None

        def failing_gen(*a, **k):
            raise RuntimeError("llm down")

        try:
            result = proactive.run_cycle_for_user(
                ivan.home, api_key="sk-test", now=now, generate=failing_gen, user_id="ivan"
            )
        finally:
            user_events.pick_due, user_events.mark_reminded = originals

        self.assertIsNotNone(result)
        self.assertFalse(result["generated_by_llm"])
        self.assertIn("搬家", result["content"])
        self.assertIn("明天", result["content"])

    def test_event_takes_priority_over_time_window(self) -> None:
        import proactive

        state = proactive.ProactiveState()
        # 22:30 同时落在 night_rest 窗口：有事件时事件优先（错过日期无法补发）
        got = proactive.pick_trigger(
            datetime(2026, 9, 15, 22, 30), state, 0.0, event=(1, "day", "面试")
        )
        self.assertEqual(got, "event_reminder")
        # 无事件时照常走时间窗
        self.assertEqual(
            proactive.pick_trigger(datetime(2026, 9, 15, 22, 30), state, 0.0), "night_rest"
        )
        # 事件也要过全局护栏（安静时段沉默）
        self.assertIsNone(
            proactive.pick_trigger(
                datetime(2026, 9, 15, 2, 0), state, 0.0, event=(1, "day", "面试")
            )
        )

    def test_low_mood_streak_softens_message(self) -> None:
        """连续低落 → awareness 带 mood_hint（生成提示转柔）。"""
        import proactive
        import daily_mood

        jack = users.create_user("jack")
        now = datetime(2026, 9, 15, 12, 0)  # 午餐窗口内，保证调度有触发点
        captured: dict = {}

        def spy_gen(trigger, persona, api_key="", fallback="", awareness=None, user_id=None):
            captured["awareness"] = awareness
            return True, "在呢。"

        originals = daily_mood.low_mood_streak
        daily_mood.low_mood_streak = lambda uid: True
        try:
            proactive.run_cycle_for_user(
                jack.home, api_key="sk-test", now=now, generate=spy_gen, user_id="jack"
            )
        finally:
            daily_mood.low_mood_streak = originals

        self.assertIn("mood_hint", captured.get("awareness") or {})
        self.assertIn("低落", captured["awareness"]["mood_hint"])


class PgBackedTestCase(unittest.TestCase):
    """真实 PG 落库验证（不可达自动跳过，CI 无 PG 也能过）。"""

    UID = f"evt_test_{os.getpid()}"

    @classmethod
    def setUpClass(cls) -> None:
        if not _pg_available():
            raise unittest.SkipTest("需要本地 PG（TEST_DATABASE_URL）")
        os.environ["DATABASE_URL"] = TEST_DSN
        import conversations as cv

        cv.close_pool()  # 之前模块可能留了指向其他库的池，重建干净

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            import conversations as cv

            with cv.pool().connection() as conn:
                conn.execute("DELETE FROM user_events WHERE user_id = %s", (cls.UID,))
                conn.execute("DELETE FROM mood_logs WHERE user_id = %s", (cls.UID,))
            cv.close_pool()
        except Exception:
            pass

    def test_events_lifecycle(self) -> None:
        import user_events

        today = date.today()
        uid = self.UID
        # 写入 + 去重
        self.assertEqual(user_events.add_events(
            uid, [{"text": "面试", "date": today.isoformat()},
                  {"text": "面试", "date": today.isoformat()},
                  {"text": "过去的坏事", "date": "2001-01-01"}]), 1)
        # 当天事件 → pick_due 返回 day 档
        got = user_events.pick_due(uid, datetime(today.year, today.month, today.day, 10, 0))
        self.assertEqual(got[2], "面试")
        user_events.mark_reminded(uid, got[0], got[1])
        # 已提醒 → 当天不再挑出；21 点 → 前一晚档给出明天的另一条事件
        self.assertIsNone(user_events.pick_due(uid, datetime(today.year, today.month, today.day, 10, 0)))
        tomorrow = today + timedelta(days=1)
        user_events.add_events(uid, [{"text": "搬家", "date": tomorrow.isoformat()}])
        got_eve = user_events.pick_due(uid, datetime(today.year, today.month, today.day, 21, 0))
        self.assertIsNotNone(got_eve)
        self.assertEqual((got_eve[1], got_eve[2]), ("eve", "搬家"))
        # upcoming 可见、finish 后消失
        self.assertEqual({e["text"] for e in user_events.upcoming(uid)}, {"面试", "搬家"})
        target = next(e for e in user_events.upcoming(uid) if e["text"] == "搬家")
        self.assertTrue(user_events.finish(uid, target["id"]))
        self.assertEqual({e["text"] for e in user_events.upcoming(uid)}, {"面试"})

    def test_mood_upsert_and_streak(self) -> None:
        import daily_mood

        uid = self.UID
        first = daily_mood.set_mood(uid, "down", "有点丧")
        self.assertIsNotNone(first)
        again = daily_mood.set_mood(uid, "great", "又行了")
        self.assertEqual(again["mood"], "开心")  # 同一天重报即改口
        rows = daily_mood.recent(uid, days=7)
        self.assertEqual(rows[-1]["day"], again["day"])
        self.assertEqual(daily_mood.today_entry(uid)["mood"], "开心")
        self.assertFalse(daily_mood.low_mood_streak(uid))  # 今天是正效价


if __name__ == "__main__":
    unittest.main()
