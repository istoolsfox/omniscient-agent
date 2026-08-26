"""游戏行为分析引擎测试：构造事件流，验证统计/画像/成就/目标/轨迹。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from games.analysis import analyze_user  # noqa: E402
from games.store import append_event  # noqa: E402


def _seed(home) -> None:
    # 2048：两局，最好 1200 分、合出 512；滑动偏右
    append_event(home, "g2048", "start", {})
    append_event(home, "g2048", "move", {"dir": "right", "gained": 8, "score": 8})
    append_event(home, "g2048", "event", {"reach": 256})
    append_event(home, "g2048", "end", {"score": 700, "max_tile": 256, "moves": 60, "duration_s": 120, "result": "over"})
    append_event(home, "g2048", "end", {"score": 1200, "max_tile": 512, "moves": 90, "duration_s": 180, "result": "over"})

    # 贪吃蛇：一局，撞墙，长度 14
    append_event(home, "snake", "start", {"size": 21})
    append_event(home, "snake", "event", {"eat": 1, "len": 4})
    append_event(home, "snake", "end", {"score": 11, "len_max": 14, "death": "wall", "duration_s": 45})

    # 五子棋：两局全败但思考很久 + 悔棋一次
    append_event(home, "gomoku", "start", {"size": 15})
    append_event(home, "gomoku", "move", {"side": "user", "x": 7, "y": 7, "think_ms": 6000})
    append_event(home, "gomoku", "move", {"side": "user", "x": 8, "y": 8, "think_ms": 4000})
    append_event(home, "gomoku", "move", {"side": "user", "x": 6, "y": 6, "think_ms": 5000})
    append_event(home, "gomoku", "event", {"undo": True, "undo_count": 1})
    append_event(home, "gomoku", "end", {"winner": "ai", "moves": 21, "think_ms_avg": 5000, "undo_count": 1, "duration_s": 90})
    append_event(home, "gomoku", "end", {"winner": "ai", "moves": 15, "think_ms_avg": 6000, "undo_count": 0, "duration_s": 60})

    # 猜拳：一局 3:1 胜，连出三次石头
    append_event(home, "rps", "start", {"config": {}})
    append_event(home, "rps", "end", {"winner": "user", "user_score": 3, "ai_score": 1, "rounds": 4,
                                      "user_move_seq": ["rock", "rock", "rock", "paper"],
                                      "ai_move_seq": ["scissors"] * 4, "strategies": ["random"] * 4})


class AnalysisTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        _seed(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_per_game_stats(self) -> None:
        result = analyze_user(self.home)
        g = result["per_game"]["g2048"]
        self.assertEqual(g["plays"], 2)
        self.assertEqual(g["best_score"], 1200)
        self.assertEqual(g["max_tile"], 512)
        self.assertEqual(g["dir_habit"].get("右"), 1)

        s = result["per_game"]["snake"]
        self.assertEqual(s["len_max"], 14)
        self.assertEqual(s["deaths"], {"wall": 1})

        w = result["per_game"]["gomoku"]
        self.assertEqual(w["plays"], 2)
        self.assertEqual(w["wins"], 0)
        self.assertEqual(w["losses"], 2)
        self.assertEqual(w["undo_count"], 1)
        self.assertEqual(w["think_s_avg"], 5.0)

        r = result["per_game"]["rps"]
        self.assertEqual(r["win_rate"], 1.0)
        self.assertEqual(r["best_streak"], 3)
        self.assertEqual(r["punch_dist"].get("石头"), 3)

    def test_profile_tags_with_evidence(self) -> None:
        result = analyze_user(self.home)
        tags = {t["tag"] for t in result["profile"]}
        self.assertIn("敢想敢拼", tags)          # 512 方块
        self.assertIn("能苟会玩", tags)          # 长度 14
        self.assertIn("深思熟虑", tags)          # 平均 5s
        self.assertIn("不服输", tags)            # 连败仍战
        self.assertIn("套路坚定", tags)          # 连出 3 次石头
        for t in result["profile"]:
            self.assertTrue(t["evidence"])       # 每条标签都有数据依据

    def test_achievements(self) -> None:
        result = analyze_user(self.home)
        amap = {a["id"]: a["unlocked"] for a in result["achievements"]}
        self.assertTrue(amap["first_play"])
        self.assertTrue(amap["all_games"])        # 种子数据四款都有 end
        self.assertTrue(amap["tile_256"])
        self.assertFalse(amap["tile_1024"])
        self.assertTrue(amap["score_1000"])
        self.assertTrue(amap["snake_12"])
        self.assertFalse(amap["gomoku_win"])
        self.assertTrue(amap["streak_3"])

    def test_goals_inference(self) -> None:
        result = analyze_user(self.home)
        goals = {(g["game"], g["goal"]) for g in result["goals"]}
        self.assertTrue(any(g == "g2048" and "1024" in t for g, t in goals))   # 512 → 冲 1024
        self.assertTrue(any(g == "gomoku" and "赢 ohmo 一局" in t for g, t in goals))

    def test_timeline_sorted_desc(self) -> None:
        result = analyze_user(self.home)
        tl = result["timeline"]
        self.assertGreater(len(tl), 0)
        self.assertEqual([t["ts"] for t in tl], sorted([t["ts"] for t in tl], reverse=True))

    def test_empty_user(self) -> None:
        empty = Path(self.tmp.name) / "nobody"
        empty.mkdir()
        result = analyze_user(empty)
        self.assertEqual(result["total_plays"], 0)
        self.assertEqual(result["profile"], [])
        self.assertEqual(len(result["achievements"]), 10)
        self.assertEqual(len(result["goals"]), 4)  # 全部"还没玩过"


class SessionStreakTestCase(unittest.TestCase):
    """连败检测与会话切分：直接构造带时间戳的终局事件（append_event 的 ts 不可控）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_ends(self, game: str, rows: list[dict]) -> None:
        path = self.home / "games" / f"{game}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def test_max_lose_streak_and_session_burst(self) -> None:
        # 五子棋：4 连败（中间夹一个平局，不打断连败计数）后赢一局；
        # 时间上全部落在 60 分钟间隔内 → 同一会话 5 局
        base = "2026-08-20T10:%02d:00+08:00"
        self._write_ends("gomoku", [
            {"type": "end", "winner": "ai",   "ts": base % 0},
            {"type": "end", "winner": "ai",   "ts": base % 5},
            {"type": "end", "winner": "draw", "ts": base % 10},
            {"type": "end", "winner": "ai",   "ts": base % 15},
            {"type": "end", "winner": "ai",   "ts": base % 30},
            {"type": "end", "winner": "user", "ts": base % 45},
        ])
        # 猜拳：第二天零散两局，与五子棋相隔一天 → 另一会话
        self._write_ends("rps", [
            {"type": "end", "winner": "user", "user_score": 3, "ai_score": 0,
             "ts": "2026-08-21T09:00:00+08:00"},
            {"type": "end", "winner": "ai", "user_score": 1, "ai_score": 3,
             "ts": "2026-08-21T18:00:00+08:00"},
        ])

        result = analyze_user(self.home)
        w = result["per_game"]["gomoku"]
        self.assertEqual(w["max_lose_streak"], 4)      # 平局不打断连败计数
        self.assertEqual(result["per_game"]["rps"]["max_lose_streak"], 1)

        sessions = result["sessions"]
        self.assertEqual(sessions["max_session_plays"], 6)   # 五子棋那一串（含最后获胜局）
        self.assertEqual(sessions["busiest_day"], "2026-08-20")
        self.assertEqual(sessions["busiest_day_plays"], 6)

        tags = {t["tag"] for t in result["profile"]}
        self.assertIn("越挫越勇", tags)                # 连败 4 局仍接着打
        evidence = next(t["evidence"] for t in result["profile"] if t["tag"] == "越挫越勇")
        self.assertIn("五子棋", evidence)

    def test_no_streak_tag_for_casual_player(self) -> None:
        self._write_ends("gomoku", [
            {"type": "end", "winner": "user", "ts": "2026-08-20T10:00:00+08:00"},
            {"type": "end", "winner": "ai", "ts": "2026-08-20T10:01:00+08:00"},
        ])
        result = analyze_user(self.home)
        tags = {t["tag"] for t in result["profile"]}
        self.assertNotIn("越挫越勇", tags)
        self.assertNotIn("拿得起放得下", tags)


if __name__ == "__main__":
    unittest.main()
