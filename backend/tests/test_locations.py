"""位置感知纯逻辑测试：坐标粗化 / 常在地推断（不依赖 PG）。"""

from __future__ import annotations

import os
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




TEST_DSN = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://jintunda@localhost:5432/ohmo_test"
)


def _pg_available(dsn: str) -> bool:
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


class RecordPgTestCaseMixin:
    """record() 落库用例的 PG 门：不可达时整类跳过（CI 无 PG 也能过）。"""

    @classmethod
    def setUpClass(cls) -> None:
        if not _pg_available(TEST_DSN):
            raise unittest.SkipTest(f"PostgreSQL 不可达（{TEST_DSN}），跳过位置落库测试")
        os.environ["DATABASE_URL"] = TEST_DSN

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            import conversations

            conversations.close_pool()
        except Exception:
            pass

    def setUp(self) -> None:
        with _conversations_pool().connection() as conn:
            conn.execute("DELETE FROM location_events WHERE user_id IN ('tz-user', 'nolabel-user')")
            conn.execute("DELETE FROM location_labels WHERE grid IN ('30.11,120.11', '30.22,120.22')")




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


class RecordLocationTestCase(RecordPgTestCaseMixin, unittest.TestCase):
    def test_record_uses_business_tz(self) -> None:
        """回归：record 的 local_date/local_hour 必须按业务时区（now_local）
        落桶——旧版用服务器系统时区，UTC 服务器上家/公司推断整体偏 8 小时。"""
        from datetime import datetime
        from unittest import mock

        import locations
        from config import local_tz

        fixed = datetime(2026, 9, 20, 23, 30, tzinfo=local_tz())
        with mock.patch.object(locations, "now_local", return_value=fixed), \
             mock.patch.object(locations, "reverse_label", return_value="杭州市"):
            r = locations.record("tz-user", 30.11, 120.11)
        self.assertEqual(r["label"], "杭州市")
        with _conversations_pool().connection() as conn:
            row = conn.execute(
                "SELECT local_date, local_hour FROM location_events "
                "WHERE user_id='tz-user' AND grid=%s",
                (r["grid"],),
            ).fetchone()
        self.assertEqual(str(row["local_date"]), "2026-09-20")
        self.assertEqual(int(row["local_hour"]), 23)

class RecordNoLabelTestCase(RecordPgTestCaseMixin, unittest.TestCase):
    def test_failed_reverse_label_not_cached(self) -> None:
        """回归：反地理编码失败（空 label）不得写入缓存表——旧版一次网络
        抖动被 ON CONFLICT 永久固化成空地名，之后再也不重试。"""
        from unittest import mock

        import locations

        with mock.patch.object(locations, "reverse_label", return_value=""):
            r = locations.record("nolabel-user", 30.22, 120.22)
        self.assertEqual(r["label"], "")
        with _conversations_pool().connection() as conn:
            n = int(conn.execute(
                "SELECT count(*)::int AS n FROM location_labels WHERE grid=%s",
                (r["grid"],),
            ).fetchone()["n"])
        self.assertEqual(n, 0)  # 失败不占坑：网络恢复后可重试


def _conversations_pool():
    """record() 用的 conversations.pool（测试 DSN）。"""
    import conversations

    return conversations.pool()


if __name__ == "__main__":
    unittest.main()
