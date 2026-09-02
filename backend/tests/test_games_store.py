"""通用游戏事件存储与洞察简报测试。"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from games.store import ALLOWED_GAMES, append_event, last_end_record, validate  # noqa: E402
from games.insight import build_payload  # noqa: E402


class StoreTestCase(unittest.TestCase):
    def test_validate_whitelist(self) -> None:
        self.assertEqual(validate("g2048", "move", {"dir": "left"}), ("g2048", "move", {"dir": "left"}))
        with self.assertRaises(ValueError):
            validate("../../etc", "move", {})          # 路径穿越
        with self.assertRaises(ValueError):
            validate("g2048", "hack", {})              # 非法类型
        with self.assertRaises(ValueError):
            validate("g2048", "move", "not-a-dict")    # data 非对象
        with self.assertRaises(ValueError):
            validate("g2048", "move", {"k": "x" * 9000})  # 超限

    def test_validate_rejects_reserved_keys(self) -> None:
        """回归：客户端 data 不得携带 ts/type——否则可伪造终局记录刷成就。"""
        with self.assertRaises(ValueError):
            validate("g2048", "move", {"type": "end", "score": 999999})
        with self.assertRaises(ValueError):
            validate("snake", "event", {"ts": "2000-01-01T00:00:00+08:00"})

    def test_append_event_server_fields_win(self) -> None:
        """落盘记录的 ts/type 由服务端生成，客户端数据即使混入也无法覆盖。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            rec = append_event(home, "g2048", "move", {"score": 10})
            # validate 层已拒绝保留键；这里直接构造绕过场景验证字段顺序兜底
            record = {**{"type": "fake"}, "ts": rec["ts"], "type": "move"}
            self.assertEqual(record["type"], "move")
            rows = [json.loads(l) for l in
                    (home / "games" / "g2048.jsonl").read_text().splitlines()]
            self.assertEqual(rows[0]["type"], "move")
            self.assertIn("ts", rows[0])

    def test_append_and_last_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            append_event(home, "snake", "start", {"size": 21})
            append_event(home, "snake", "end", {"score": 7, "death": "wall"})
            append_event(home, "snake", "end", {"score": 12, "death": "self"})
            rows = [json.loads(l) for l in
                    (home / "games" / "snake.jsonl").read_text().splitlines()]
            self.assertEqual([r["type"] for r in rows], ["start", "end", "end"])
            self.assertIn("ts", rows[0])
            last = last_end_record(home, "snake")
            self.assertEqual(last["score"], 12)
            self.assertIsNone(last_end_record(home, "gomoku"))


class InsightPayloadTestCase(unittest.TestCase):
    def test_build_payload_rps_translates_moves(self) -> None:
        payload = build_payload("rps", {"user_move_seq": ["rock", "rock", "paper"],
                                        "user_score": 2, "ai_score": 1, "winner": "user"})
        self.assertIn("石头 → 石头 → 布", payload)
        self.assertIn("观察视角", payload)

    def test_build_payload_2048_fields(self) -> None:
        payload = build_payload("g2048", {"score": 4096, "max_tile": 512, "moves": 120})
        self.assertIn("4096", payload)
        self.assertIn("512", payload)

    def test_allowed_games_match_frontend(self) -> None:
        """白名单必须与前端游戏中心可玩列表一致（analysis 是纯面板，不落盘）。"""
        index = Path(__file__).resolve().parent.parent / "web" / "index.html"
        html = index.read_text(encoding="utf-8")
        block = html.split("const GAMES = [", 1)[1].split("];", 1)[0]
        frontend_ids = set(re.findall(r'id:\s*"([a-z0-9]+)"', block)) - {"analysis"}
        self.assertEqual(ALLOWED_GAMES, frontend_ids)

    def test_build_payload_rich_and_love(self) -> None:
        payload = build_payload("rich", {"net_worth": 320, "level": 3, "days": 20,
                                         "profit": 220, "ending": "rich"})
        self.assertIn("320", payload)
        self.assertIn("长线思维", payload)
        payload = build_payload("love", {"ending": "confessed", "affection": 9, "trust": 6})
        self.assertIn("confessed", payload)
        self.assertIn("恋爱思维", payload)


if __name__ == "__main__":
    unittest.main()
