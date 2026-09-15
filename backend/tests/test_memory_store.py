"""MemoryStore（统一记忆存取）与 SedimentService 纯函数的测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from adapters.memory_store import OhmoWorkspaceMemoryStore  # noqa: E402
from core.ports import MemoryUnavailable  # noqa: E402
from services.sediment import (  # noqa: E402
    SedimentScheduler,
    extract_facts_from_reply,
)


class MemoryStoreReadTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.mem = self.home / ".ohmo" / "memory"
        self.mem.mkdir(parents=True)
        (self.mem / "用户做全栈.md").write_text("用户在做全栈项目", encoding="utf-8")
        (self.mem / "用户喜欢暗色.md").write_text("用户偏好暗色界面", encoding="utf-8")
        self.store = OhmoWorkspaceMemoryStore()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_list_and_read(self) -> None:
        files = self.store.list_markdowns(self.home)
        self.assertEqual(len(files), 2)
        texts = self.store.read_texts(self.home, max_chars=100)
        self.assertEqual(len(texts), 2)

    def test_exists_by_title(self) -> None:
        self.assertTrue(self.store.exists(self.home, "用户做全栈"))
        self.assertFalse(self.store.exists(self.home, "不存在"))

    def test_missing_dir_is_empty(self) -> None:
        empty = Path(self.tmp.name) / "nope"
        self.assertEqual(self.store.list_markdowns(empty), [])
        self.assertEqual(self.store.read_texts(empty), [])

    def test_list_entries_sorted_and_shaped(self) -> None:
        entries = self.store.list_entries(self.home)
        self.assertEqual(len(entries), 2)
        for e in entries:
            self.assertTrue(e.title)
            self.assertTrue(e.content)
            self.assertTrue(e.updated_at)  # ISO 时间戳
        # 最近更新的在前（显式 mtime：同秒创建的文件 mtime 粒度不足以区分先后）
        import os
        import time as _t

        p = self.mem / "用户爱爬山.md"
        p.write_text("用户喜欢周末爬山", encoding="utf-8")
        later = _t.time() + 3600
        os.utime(p, (later, later))
        titles = [e.title for e in self.store.list_entries(self.home)]
        self.assertEqual(titles[0], "用户爱爬山")

    def test_read_entry_and_delete(self) -> None:
        self.assertEqual(self.store.read_entry(self.home, "用户做全栈"), "用户在做全栈项目")
        self.assertIsNone(self.store.read_entry(self.home, "不存在"))
        self.assertTrue(self.store.delete(self.home, "用户做全栈"))
        self.assertFalse(self.store.exists(self.home, "用户做全栈"))
        self.assertFalse(self.store.delete(self.home, "用户做全栈"))  # 再删 → False

    def test_delete_rejects_traversal(self) -> None:
        """路径穿越一律拒绝：越界标题/分隔符/相对引用都不可能删到目录外文件。"""
        outside = self.home / "evil.md"
        outside.write_text("机密", encoding="utf-8")
        self.assertFalse(self.store.delete(self.home, "../evil"))
        self.assertFalse(self.store.delete(self.home, ".."))
        self.assertFalse(self.store.delete(self.home, "a/b"))
        self.assertFalse(self.store.delete(self.home, ""))
        self.assertTrue(outside.exists(), "目录外文件必须原样保留")
        # .md 后缀也接受（面板可能把标题带后缀传回）
        (self.mem / "带后缀.md").write_text("x", encoding="utf-8")
        self.assertTrue(self.store.delete(self.home, "带后缀.md"))

    def test_add_unavailable_raises_memory_unavailable(self) -> None:
        """无 ohmo 组件的环境（本测试 .venv）必须显式抛 MemoryUnavailable，
        让调用方降级 PG——绝不能静默吞掉（P0 断链修复的回归锚）。"""
        with self.assertRaises(MemoryUnavailable):
            self.store.add(self.home, "全新记忆主题", "内容")


class ExtractFactsTestCase(unittest.TestCase):
    def test_plain_array(self) -> None:
        self.assertEqual(extract_facts_from_reply('["用户在做全栈项目","用户偏好暗色"]'),
                         ["用户在做全栈项目", "用户偏好暗色"])

    def test_wrapped_in_prose_and_code_fence(self) -> None:
        raw = '好的，提取如下：\n```json\n["事实A"]\n```'
        self.assertEqual(extract_facts_from_reply(raw), ["事实A"])

    def test_garbage_returns_empty(self) -> None:
        self.assertEqual(extract_facts_from_reply("没有数组"), [])
        self.assertEqual(extract_facts_from_reply('{"not":"a list"}'), [])

    def test_max_three(self) -> None:
        raw = '["a","b","c","d"]'
        self.assertEqual(len(extract_facts_from_reply(raw)), 3)


class ExtractPayloadTestCase(unittest.TestCase):
    """事实+事件双通道提取（事件型主动关怀的入口解析）。"""

    TODAY = date(2026, 9, 15)

    def test_object_format_with_events(self) -> None:
        from services.sediment import extract_payload_from_reply

        raw = ('{"facts": ["用户在做全栈项目"], "events": ['
               '{"text": "下周三面试", "date": "2026-09-23"}, '
               '{"text": "过期", "date": "2001-01-01"}, '
               '{"text": "太远", "date": "2099-01-01"}, '
               '{"text": "日期乱写", "date": "下周三"}]}')
        facts, events = extract_payload_from_reply(raw, today=self.TODAY)
        self.assertEqual(facts, ["用户在做全栈项目"])
        self.assertEqual(events, [{"text": "下周三面试", "date": "2026-09-23"}])

    def test_object_wrapped_in_prose(self) -> None:
        from services.sediment import extract_payload_from_reply

        raw = '提取结果：\n```json\n{"facts": ["A"], "events": [{"text": "搬家", "date": "2026-09-21"}]}\n```'
        facts, events = extract_payload_from_reply(raw, today=self.TODAY)
        self.assertEqual(facts, ["A"])
        self.assertEqual(events, [{"text": "搬家", "date": "2026-09-21"}])

    def test_event_cap_three(self) -> None:
        from services.sediment import extract_payload_from_reply

        evs = ",".join(f'{{"text": "事{i}", "date": "2026-09-2{ i % 8 + 0 }"}}' for i in range(6))
        raw = '{"facts": [], "events": [' + evs + "]}"
        _facts, events = extract_payload_from_reply(raw, today=self.TODAY)
        self.assertEqual(len(events), 3)

    def test_garbage(self) -> None:
        from services.sediment import extract_payload_from_reply

        self.assertEqual(extract_payload_from_reply("没有 json", today=self.TODAY), ([], []))
        self.assertEqual(extract_payload_from_reply("", today=self.TODAY), ([], []))


class SedimentSchedulerTestCase(unittest.TestCase):
    def test_cooldown_blocks_second_run(self) -> None:
        done = threading.Event()
        calls: list[str] = []

        class FakeService:
            def run(self, user, conv_id):
                calls.append(conv_id)
                done.set()
                return {"ok": True}

        sched = SedimentScheduler(FakeService(), cooldown=60.0)
        user = object()
        allow = lambda conv_id: True  # noqa: E731

        sched.maybe_run_async(user, "conv1", should_sediment=allow)
        self.assertTrue(done.wait(timeout=5), "首次应触发沉淀")

        # 冷却期内第二次：不应再跑
        sched.maybe_run_async(user, "conv1", should_sediment=allow)
        import time as _t

        _t.sleep(0.3)
        self.assertEqual(len(calls), 1, "冷却期内不得重复触发（防刷 LLM）")

        sched.forget("conv1")
        done2 = threading.Event()
        FakeService.run = lambda self_, user, conv_id: done2.set() or {"ok": True}  # type: ignore
        sched2 = SedimentScheduler(FakeService(), cooldown=60.0)
        sched2.maybe_run_async(user, "conv1", should_sediment=lambda c: False)
        self.assertFalse(done2.wait(timeout=0.3), "should_sediment=False 时不得触发")


if __name__ == "__main__":
    unittest.main()
