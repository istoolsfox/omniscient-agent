"""awareness 感知层（作息/位置/关系阶段）纯函数测试。"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import awareness as aw  # noqa: E402


class WakeWindowTestCase(unittest.TestCase):
    def test_empty_falls_back(self):
        r = aw.wake_window([], datetime(2026, 1, 1, 12, 0))
        self.assertTrue(r["awake_now"])
        self.assertFalse(r["night_owl"])

    def test_night_owl_detected(self):
        r = aw.wake_window([0, 1, 23, 22], datetime(2026, 1, 1, 12, 0))
        self.assertTrue(r["night_owl"])

    def test_night_owl_awake_after_midnight(self):
        """回归：夜猫（活跃 22-24 与 0-2）凌晨 0:30 必须判为醒着——
        旧版恒真条件把窗口起点抬到 22 又不做跨零点判定，凌晨反而判睡着。"""
        r = aw.wake_window([0, 1, 23, 22], datetime(2026, 1, 1, 0, 30))
        self.assertTrue(r["awake_now"])
        r2 = aw.wake_window([0, 1, 23, 22], datetime(2026, 1, 1, 15, 0))
        self.assertFalse(r2["awake_now"])  # 下午 3 点在睡（夜猫作息）

    def test_normal_worker(self):
        r = aw.wake_window([8, 9, 12, 18, 20], datetime(2026, 1, 1, 12, 0))
        self.assertFalse(r["night_owl"])
        self.assertTrue(r["awake_now"])


class LocationTestCase(unittest.TestCase):
    def test_home(self):
        self.assertEqual(aw.current_location(["下班回家，在客厅瘫着"])["location"], "home")

    def test_travel(self):
        self.assertEqual(aw.current_location(["明天出差去上海，住酒店"])["location"], "travel")

    def test_none(self):
        self.assertIsNone(aw.current_location(["今天心情不错"])["location"])

    def test_empty_list(self):
        self.assertIsNone(aw.current_location([])["location"])


class RelationshipStageTestCase(unittest.TestCase):
    NOW = datetime(2026, 8, 27, 12, 0)

    def test_first_day_fresh(self):
        r = aw.relationship_stage(self.NOW, 2, 0, self.NOW)
        self.assertEqual(r["stage"], "初识")

    def test_long_term_intimate(self):
        first = self.NOW - timedelta(days=90)
        r = aw.relationship_stage(first, 800, 25, self.NOW)
        self.assertEqual(r["stage"], "默契")
        self.assertGreaterEqual(r["intimacy"], 1.1)

    def test_stage_reachable(self):
        """回归：最高阶段"默契"必须数学可达——旧版三项封顶和 1.556 < 阈值 1.6，
        任何用户都永远停在"亲密"。用同一条公式算封顶和钉住可达性。"""
        ceiling = (
            1.4 * 0.55 + 1.2 * 0.28 + 1.6 * 0.3
        )
        top_threshold = max(t for _, _, t in aw.STAGES)
        self.assertGreater(
            ceiling, top_threshold,
            f"亲密度三项封顶和 {ceiling:.3f} 必须 > 最高阶段阈值 {top_threshold}，"
            "否则该阶段永远不可达",
        )
        # 封顶组合确实落在最高阶段（不是纸面可达、实际还差临门一脚）
        r = aw.relationship_stage(
            self.NOW - timedelta(days=90), 800, 25, self.NOW
        )
        self.assertEqual(r["stage"], aw.STAGES[-1][0])

    def test_stage_address(self):
        self.assertEqual(aw.stage_address("初识"), "你好")
        self.assertEqual(aw.stage_address("默契"), "")

    def test_stage_tone(self):
        self.assertIn("老朋友", aw.stage_tone("亲密"))


if __name__ == "__main__":
    unittest.main()
