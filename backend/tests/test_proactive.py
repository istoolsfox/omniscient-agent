"""主动性关怀调度器测试：假时钟 + 假生成器，不依赖网络。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402


def _dt(*args) -> datetime:
    return datetime(*args)


class ProactiveTestCase(unittest.TestCase):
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

    # ---------- pick_trigger 纯逻辑 ----------

    def test_eligible_memory_tolerates_aware_now(self) -> None:
        """回归：now 为业务时区 aware 时间、callbacks 是旧版落盘的 naive 日期串
        ——相减曾直接 TypeError，且发生在 try 之外，该用户全部主动关怀永久停发。"""
        from datetime import timezone as _tz

        import proactive

        home = Path(self.tmp.name) / "aware-user"
        mem = home / ".ohmo" / "memory"
        mem.mkdir(parents=True)
        mem_file = mem / "旧事.md"
        mem_file.write_text("用户提过想去敦煌。", encoding="utf-8")
        import os as _os

        aware_now = datetime(2026, 9, 1, 12, 0, tzinfo=_tz.utc)
        old = aware_now.timestamp() - 10 * 86400  # 距注入的 now 10 天，满足回访年龄
        _os.utime(mem_file, (old, old))
        state = proactive.ProactiveState(callbacks={"旧事": "2026-01-01"})
        got = proactive.eligible_memory(home, state, aware_now)
        self.assertIsNotNone(got, "aware now + naive 旧日期串必须正常回访，不能崩")
        self.assertEqual(got[0], "旧事")

    def test_eligible_memory_recent_callback_skipped(self) -> None:
        """7 天内提过的记忆不再回访。"""
        import proactive

        home = Path(self.tmp.name) / "recent-user"
        mem = home / ".ohmo" / "memory"
        mem.mkdir(parents=True)
        mem_file = mem / "近况.md"
        mem_file.write_text("刚聊过的内容。", encoding="utf-8")
        state = proactive.ProactiveState()
        aware_now = proactive.now_local()
        state.callbacks["近况"] = (aware_now - timedelta(days=1)).isoformat()
        got = proactive.eligible_memory(home, state, aware_now)
        self.assertIsNone(got, "7 天内提过的记忆不应再被挑中")

    def test_lunch_window_triggers(self) -> None:
        import proactive

        state = proactive.ProactiveState()
        self.assertEqual(proactive.pick_trigger(_dt(2026, 8, 24, 12, 0), state, 0.0), "lunch")

    def test_night_rest_priority_over_others(self) -> None:
        import proactive

        # 22:30 同时落在 night_rest 窗口，且优先级最高
        state = proactive.ProactiveState()
        self.assertEqual(
            proactive.pick_trigger(_dt(2026, 8, 24, 22, 30), state, 0.0), "night_rest"
        )

    def test_quiet_hours_silent(self) -> None:
        import proactive

        state = proactive.ProactiveState()
        self.assertIsNone(proactive.pick_trigger(_dt(2026, 8, 24, 2, 0), state, 0.0))
        self.assertIsNone(proactive.pick_trigger(_dt(2026, 8, 24, 23, 50), state, 0.0))

    def test_outside_all_windows_no_trigger(self) -> None:
        import proactive

        state = proactive.ProactiveState()
        # 10:00 不在任何窗口、无历史活动 → 沉默
        self.assertIsNone(proactive.pick_trigger(_dt(2026, 8, 24, 10, 0), state, 0.0))

    def test_active_conversation_not_interrupted(self) -> None:
        import proactive

        state = proactive.ProactiveState()
        now = _dt(2026, 8, 24, 12, 0)
        five_min_ago = now.timestamp() - 300
        self.assertIsNone(proactive.pick_trigger(now, state, five_min_ago))

    def test_min_interval_throttle(self) -> None:
        import proactive

        now = _dt(2026, 8, 24, 18, 30)  # dinner 窗口
        state = proactive.ProactiveState(date="2026-08-24", last_sent_ts=now.timestamp() - 3600)
        # 1 小时前刚发过 → 节流沉默
        self.assertIsNone(proactive.pick_trigger(now, state, 0.0))
        # 4 小时前发的 → 允许
        state.last_sent_ts = now.timestamp() - 4 * 3600
        self.assertEqual(proactive.pick_trigger(now, state, 0.0), "dinner")

    def test_daily_cap(self) -> None:
        import proactive

        now = _dt(2026, 8, 24, 18, 30)
        state = proactive.ProactiveState(
            date="2026-08-24", count_today=proactive.DAILY_MAX,
            last_sent_ts=now.timestamp() - 5 * 3600,
        )
        self.assertIsNone(proactive.pick_trigger(now, state, 0.0))

    def test_window_only_once_per_day(self) -> None:
        import proactive

        now = _dt(2026, 8, 24, 12, 30)
        state = proactive.ProactiveState(date="2026-08-24", sent_windows=["lunch"])
        self.assertIsNone(proactive.pick_trigger(now, state, 0.0))

    def test_date_rollover_resets_windows(self) -> None:
        import proactive

        state = proactive.ProactiveState(
            date="2026-08-23",
            sent_windows=["morning", "lunch", "dinner", "night_rest"],
            count_today=proactive.DAILY_MAX,
            last_sent_ts=_dt(2026, 8, 23, 23, 0).timestamp(),
        )
        # 新的一天早晨 → 窗口与计数重置，morning 可发
        self.assertEqual(
            proactive.pick_trigger(_dt(2026, 8, 24, 7, 30), state, 0.0), "morning"
        )
        self.assertEqual(state.date, "2026-08-24")
        self.assertEqual(state.sent_windows, [])

    def test_long_silence_checkin(self) -> None:
        import proactive

        now = _dt(2026, 8, 24, 15, 0)  # 白天但不在任何窗口
        seven_hours_ago = now.timestamp() - 7 * 3600
        state = proactive.ProactiveState()
        self.assertEqual(proactive.pick_trigger(now, state, seven_hours_ago), "silence_checkin")
        # 沉默不足阈值 → 不发
        two_hours_ago = now.timestamp() - 2 * 3600
        self.assertIsNone(proactive.pick_trigger(now, state, two_hours_ago))

    # ---------- 端到端：outbox + 状态持久化 ----------

    def test_run_cycle_writes_outbox_and_state(self) -> None:
        import proactive

        alice = users.create_user("carol")
        fake_gen = lambda *a, **k: (True, "到饭点了，去吃点好的呀。")  # noqa: E731

        result = proactive.run_cycle_for_user(
            alice.home, api_key="sk-test", now=_dt(2026, 8, 24, 12, 0), generate=fake_gen
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["trigger"], "lunch")
        self.assertTrue(result["generated_by_llm"])

        # outbox 落盘可读
        rows, offset = proactive.read_outbox(alice.home)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "到饭点了，去吃点好的呀。")

        # 同一窗口第二次不发
        again = proactive.run_cycle_for_user(
            alice.home, api_key="sk-test", now=_dt(2026, 8, 24, 12, 40), generate=fake_gen
        )
        self.assertIsNone(again)

        # 状态持久化校验：date 必须落盘为当天（翻日标记不能丢）
        state = proactive._load_state(alice.home)
        self.assertEqual(state.date, "2026-08-24")
        self.assertEqual(state.sent_windows, ["lunch"])
        self.assertEqual(state.count_today, 1)

    def test_same_window_no_resend_when_interval_small(self) -> None:
        """回归：MIN_INTERVAL 调小后，同窗一天一次的护栏必须依然生效。"""
        import proactive

        dave = users.create_user("dave")
        fake_gen = lambda *a, **k: (True, "嗨。")  # noqa: E731
        original_interval = proactive.MIN_INTERVAL
        proactive.MIN_INTERVAL = 60  # 只剩全局 60 秒节流，暴露窗口去重逻辑
        try:
            first = proactive.run_cycle_for_user(
                dave.home, api_key="sk-test", now=_dt(2026, 8, 24, 17, 5), generate=fake_gen
            )
            self.assertIsNotNone(first)
            # 同一晚餐窗口内 10 分钟后再判定 → 不允许重发
            second = proactive.run_cycle_for_user(
                dave.home, api_key="sk-test", now=_dt(2026, 8, 24, 17, 15), generate=fake_gen
            )
            self.assertIsNone(second)
        finally:
            proactive.MIN_INTERVAL = original_interval

    # ---------- 记忆回调（"突然想起你"） ----------

    def _make_old_memory(self, home, name: str, age_days: float, content: str = "我想去新疆自驾") -> None:
        import os
        from datetime import timedelta

        import proactive

        mem = home / proactive.MEMORY_DIR
        mem.mkdir(parents=True, exist_ok=True)
        p = mem / f"{name}.md"
        p.write_text(content, encoding="utf-8")
        # 相对测试锚定时间（而非真实时钟）倒推 mtime——否则测试随日期漂移而失效
        old = (_dt(2026, 8, 24, 15, 0) - timedelta(days=age_days)).timestamp()
        os.utime(p, (old, old))

    def test_eligible_memory_filters_by_age_and_revisit(self) -> None:
        import proactive

        eve = users.create_user("eve")
        state = proactive.ProactiveState()
        self.assertIsNone(proactive.eligible_memory(eve.home, state, _dt(2026, 8, 24, 15, 0)))

        # 太新（1 天）→ 不合格
        self._make_old_memory(eve.home, "new_mem", age_days=1)
        self.assertIsNone(proactive.eligible_memory(eve.home, state, _dt(2026, 8, 24, 15, 0)))

        # 足够旧 → 合格
        self._make_old_memory(eve.home, "xinjiang", age_days=5)
        got = proactive.eligible_memory(eve.home, state, _dt(2026, 8, 24, 15, 0))
        self.assertIsNotNone(got)
        self.assertIn(got[0], ("new_mem", "xinjiang"))  # new_mem 太新会被过滤，实际只会挑 xinjiang
        self.assertEqual(got[0], "xinjiang")

        # 7 天内提起过 → 不再重复
        state.callbacks["xinjiang"] = "2026-08-22"
        self.assertIsNone(proactive.eligible_memory(eve.home, state, _dt(2026, 8, 24, 15, 0)))

    def test_memory_callback_end_to_end(self) -> None:
        import proactive

        finn = users.create_user("finn")
        self._make_old_memory(finn.home, "xinjiang", age_days=5, content="计划明年去新疆自驾")
        fake_gen = lambda *a, **k: (True, "想起你说过想去新疆自驾，计划得怎么样啦？")  # noqa: E731

        # 15:00 白天、无任何窗口命中、有可回访记忆 → memory_callback
        result = proactive.run_cycle_for_user(
            finn.home, api_key="sk-test", now=_dt(2026, 8, 24, 15, 0), generate=fake_gen
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["trigger"], "memory_callback")
        self.assertIn("新疆", result["content"])

        # 状态里记住了这条记忆，当天不再重复
        state = proactive._load_state(finn.home)
        self.assertIn("xinjiang", state.callbacks)

        again = proactive.run_cycle_for_user(
            finn.home, api_key="sk-test", now=_dt(2026, 8, 24, 15, 30),
            generate=lambda *a, **k: (True, "又来了"),
        )
        self.assertIsNone(again)  # 同窗一天一次护栏

    def test_memory_callback_fallback_template(self) -> None:
        import proactive

        gary = users.create_user("gary")
        self._make_old_memory(gary.home, "健身计划", age_days=10, content="打算开始健身")

        def failing_gen(*a, **k):
            raise RuntimeError("llm down")

        result = proactive.run_cycle_for_user(
            gary.home, api_key="sk-test", now=_dt(2026, 8, 24, 15, 0), generate=failing_gen
        )
        self.assertIsNotNone(result)
        self.assertFalse(result["generated_by_llm"])
        self.assertIn("健身计划", result["content"])  # 降级模板带上记忆标题

    def test_llm_failure_falls_back_to_template(self) -> None:
        import proactive

        class BoomClient:
            class chat:  # noqa: N4001
                class completions:  # noqa: N4001
                    @staticmethod
                    def create(**kwargs):
                        raise RuntimeError("network down")

        ok, text = proactive.generate_message(
            "lunch", persona="", api_key="sk-test", client=BoomClient(),
            fallback="到饭点了，去吃点好的。",
        )
        self.assertFalse(ok)
        self.assertEqual(text, "到饭点了，去吃点好的。")

    def test_generate_message_parses_fake_response(self) -> None:
        import proactive

        class FakeResp:
            class choices:  # noqa: N4001
                pass

        resp = type("R", (), {})()
        msg = type("M", (), {"content": '"午饭记得吃呀"'})()
        choice = type("C", (), {"message": msg})()
        resp.choices = [choice]

        class FakeCompletions:
            @staticmethod
            def create(**kwargs):
                return resp

        class FakeClient:
            chat = type("chat", (), {"completions": FakeCompletions})()

        ok, text = proactive.generate_message(
            "lunch", persona="", api_key="sk-test", client=FakeClient()
        )
        self.assertTrue(ok)
        self.assertEqual(text, "午饭记得吃呀")


if __name__ == "__main__":
    unittest.main()
