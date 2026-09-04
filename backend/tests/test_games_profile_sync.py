"""游戏画像反哺（profile_sync）测试：段落写入/幂等/清理/无数据。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from games.profile_sync import END, START, build_section, sync_game_profile  # noqa: E402
from games.store import append_event  # noqa: E402


def _seed(home: Path) -> None:
    """构造一个有画像的游戏轨迹：猜拳连胜 + 五子棋两败 + 大富翁盈利。"""
    append_event(home, "rps", "start", {})
    append_event(home, "rps", "end", {
        "winner": "user", "user_score": 3, "ai_score": 1, "rounds": 4,
        "user_move_seq": ["rock", "rock", "rock", "paper"],
        "ai_move_seq": ["scissors"] * 4, "strategies": ["random"] * 4,
    })
    append_event(home, "gomoku", "start", {"size": 15})
    append_event(home, "gomoku", "end", {"winner": "ai", "moves": 21, "think_ms_avg": 4000,
                                         "undo_count": 0, "duration_s": 90})
    append_event(home, "gomoku", "end", {"winner": "ai", "moves": 15, "think_ms_avg": 5000,
                                         "undo_count": 0, "duration_s": 60})
    append_event(home, "rich", "start", {"days": 20, "cash": 100})
    append_event(home, "rich", "end", {"days": 20, "cash": 240, "stock": 0, "level": 3, "rep": 70,
                                       "net_worth": 340, "profit": 240, "cause": "settled",
                                       "ending": "rich"})


class ProfileSyncTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / ".ohmo").mkdir(parents=True, exist_ok=True)
        self.md = self.home / ".ohmo" / "user.md"
        self.md.write_text("# user.md\n\n用户春刚，正在开发 ohmo。\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_section_written_and_keeps_base(self) -> None:
        _seed(self.home)
        self.assertTrue(sync_game_profile(self.home))
        text = self.md.read_text(encoding="utf-8")
        self.assertIn("# user.md", text)                       # 原有内容保留
        self.assertIn("用户春刚，正在开发 ohmo。", text)
        self.assertIn(START, text)
        self.assertIn(END, text)
        self.assertIn("## 游戏画像", text)
        self.assertIn("行为标签", text)
        self.assertIn("战绩速览", text)                          # 有各游戏高光
        self.assertIn("大富翁", text)

    def test_idempotent_and_updated(self) -> None:
        _seed(self.home)
        sync_game_profile(self.home)
        first = self.md.read_text(encoding="utf-8")
        self.assertFalse(sync_game_profile(self.home))          # 数据没变 → 无写入
        self.assertEqual(first, self.md.read_text(encoding="utf-8"))
        self.assertEqual(first.count(START), 1)                 # 不堆积

        # 追加新一局 → 段落更新且仍只有一份
        append_event(self.home, "snake", "start", {"size": 21})
        append_event(self.home, "snake", "end", {"score": 9, "len_max": 12, "death": "wall",
                                                 "duration_s": 50})
        self.assertTrue(sync_game_profile(self.home))
        second = self.md.read_text(encoding="utf-8")
        self.assertEqual(second.count(START), 1)
        self.assertIn("贪吃蛇", second)

    def test_empty_data_strips_section(self) -> None:
        _seed(self.home)
        sync_game_profile(self.home)
        # 沙箱换新（模拟数据清空）：段落应被移除而非留空标题
        (self.home / "games").mkdir(exist_ok=True)
        for f in (self.home / "games").glob("*.jsonl"):
            f.unlink()
        self.assertTrue(sync_game_profile(self.home))
        text = self.md.read_text(encoding="utf-8")
        self.assertNotIn(START, text)
        self.assertNotIn("## 游戏画像", text)
        self.assertIn("用户春刚", text)                          # 基础内容不受影响

    def test_build_section_none_without_plays(self) -> None:
        self.assertIsNone(build_section({"total_plays": 0, "profile": [], "goals": [], "per_game": {}}))

    def test_missing_user_md_created(self) -> None:
        self.md.unlink()
        _seed(self.home)
        self.assertTrue(sync_game_profile(self.home))
        self.assertIn("## 游戏画像", self.md.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
