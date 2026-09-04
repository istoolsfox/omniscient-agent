"""位置感知纯逻辑测试：坐标粗化 / 常在地推断（不依赖 PG）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from awareness import infer_place  # noqa: E402
from locations import coarse_grid  # noqa: E402


class CoarseGridTestCase(unittest.TestCase):
    def test_two_decimals(self) -> None:
        # 4 位小数精确到百米级，必须被抹掉：只保留 2 位（≈1.1km）
        self.assertEqual(coarse_grid(30.12345, 120.67890), "30.12,120.68")
        self.assertEqual(coarse_grid(-33.86, 151.20), "-33.86,151.20")

    def test_close_points_share_grid(self) -> None:
        # 同一 0.01° 网格内的两点（避开 .XX5 边界）
        self.assertEqual(coarse_grid(30.1234, 120.6789), coarse_grid(30.1249, 120.6794))

    def test_non_negative_padding(self) -> None:
        self.assertEqual(coarse_grid(0.0, 0.0), "0.00,0.00")


class InferPlaceTestCase(unittest.TestCase):
    def test_home_by_night_and_work_by_day(self) -> None:
        summary = {
            "night": {"30.10,120.10": 8},
            "work": {"30.20,120.20": 12},
            "labels": {"30.10,120.10": "杭州市 西湖区", "30.20,120.20": "杭州市 余杭区"},
        }
        r = infer_place(summary, latest="30.10,120.10")
        self.assertEqual(r["place"], "home")
        self.assertEqual(r["label"], "杭州市 西湖区")
        r = infer_place(summary, latest="30.20,120.20")
        self.assertEqual(r["place"], "work")

    def test_out_when_not_home_or_work(self) -> None:
        summary = {
            "night": {"30.10,120.10": 6},
            "work": {"30.20,120.20": 5},
            "labels": {"31.00,121.00": "上海市"},
        }
        r = infer_place(summary, latest="31.00,121.00")
        self.assertEqual(r["place"], "out")
        self.assertEqual(r["label"], "上海市")

    def test_single_occurrence_not_trusted(self) -> None:
        # 只出现 1 个小时 → 不足以定义家/公司
        summary = {"night": {"30.10,120.10": 1}, "work": {}, "labels": {}}
        r = infer_place(summary, latest="30.10,120.10")
        self.assertEqual(r["place"], "out")
        self.assertIsNone(r["home_grid"])

    def test_no_data(self) -> None:
        r = infer_place({"night": {}, "work": {}, "labels": {}}, latest=None)
        self.assertIsNone(r["place"])
        self.assertIsNone(r["label"])

    def test_latest_defaults_to_summary(self) -> None:
        summary = {"night": {"30.10,120.10": 3}, "work": {},
                   "labels": {"30.10,120.10": "x"}, "latest": "30.10,120.10"}
        self.assertEqual(infer_place(summary)["place"], "home")


if __name__ == "__main__":
    unittest.main()
