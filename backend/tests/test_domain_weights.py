"""知识域权重测试：纯策略（sanitize/effective/adapt）+ 持久化 + 自适应门控。

学科清单来自真实语料目录（backend/knowledge/），所以断言只锚定
"包含已知学科"而不锁死具体清单——加新学科不该破坏这里。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import domain_weights as dw  # noqa: E402


class DiscoverTestCase(unittest.TestCase):
    def test_known_domains_present(self) -> None:
        domains = dw.discover_domains()
        self.assertIn("tcm", domains)
        self.assertIn("daoism", domains)
        self.assertEqual(domains, sorted(domains), "排序稳定（索引/测试可复现）")

    def test_labels(self) -> None:
        self.assertEqual(dw.label_of("tcm"), "中医养生")
        self.assertEqual(dw.label_of("not-a-domain"), "not-a-domain", "未知学科原样显示")


class SanitizeTestCase(unittest.TestCase):
    def test_defaults_all_equal(self) -> None:
        values = dw.sanitize({})
        self.assertTrue(values)
        self.assertEqual(set(values.values()), {dw.DEFAULT_WEIGHT}, "初始必须全员均一")
        self.assertEqual(set(values), set(dw.discover_domains()))

    def test_clamps_and_drops_unknown(self) -> None:
        domains = dw.discover_domains()
        raw = {domains[0]: 5.0, domains[1]: -1.0, "hack": 1.0, domains[2]: float("nan")}
        values = dw.sanitize(raw)
        self.assertEqual(values[domains[0]], 1.0, "超界钳到 1")
        self.assertEqual(values[domains[1]], 0.0, "负数钳到 0")
        self.assertNotIn("hack", values, "未知学科直接丢弃")
        self.assertEqual(values[domains[2]], dw.DEFAULT_WEIGHT, "NaN 回默认")


class EffectiveTestCase(unittest.TestCase):
    def test_equal_weights_are_neutral(self) -> None:
        eff = dw.effective(dw.sanitize({}))
        self.assertEqual(set(eff.values()), {1.0}, "全员相等 → 全 1.0，不改变检索校准")

    def test_relative_scaling(self) -> None:
        eff = dw.effective({"tcm": 0.9, "daoism": 0.45})
        self.assertAlmostEqual(eff["tcm"], 1.0)
        self.assertAlmostEqual(eff["daoism"], 0.5, "按最大值归一：相对语义")

    def test_all_zero_means_nothing(self) -> None:
        self.assertEqual(set(dw.effective({"tcm": 0.0}).values()), {0.0})


class AdaptTestCase(unittest.TestCase):
    def test_matched_boosts_others_decay(self) -> None:
        base = {"tcm": 0.5, "daoism": 0.5, "philosophy": 0.5}
        out = dw.adapt(base, ["tcm"])
        self.assertGreater(out["tcm"], 0.5, "命中的学科要抬")
        self.assertLess(out["daoism"], 0.5, "未命中的要轻轻放掉")
        self.assertGreaterEqual(out["daoism"], dw.MIN_ADAPTED, "衰减有下限——不许饿死")

    def test_empty_hits_unchanged(self) -> None:
        base = {"tcm": 0.7}
        self.assertEqual(dw.adapt(base, []), base, "沉默不漂移")

    def test_bounds_never_violated(self) -> None:
        values = {"tcm": 1.0, "daoism": 0.1}
        for _ in range(50):  # 反复自适应也不许越界
            values = dw.adapt(values, ["tcm"])
        self.assertLessEqual(values["tcm"], 1.0)
        self.assertGreaterEqual(values["daoism"], dw.MIN_ADAPTED)


class PersistenceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_defaults_when_missing_or_corrupt(self) -> None:
        prefs = dw.load(self.home)
        self.assertTrue(prefs.auto)
        self.assertEqual(set(prefs.values.values()), {dw.DEFAULT_WEIGHT})
        (self.home / dw.WEIGHTS_FILE).parent.mkdir(parents=True)
        (self.home / dw.WEIGHTS_FILE).write_text("{bad json", encoding="utf-8")
        self.assertEqual(dw.load(self.home).values, prefs.values, "损坏回默认")

    def test_save_load_roundtrip(self) -> None:
        prefs = dw.WeightPrefs(auto=False, values=dw.sanitize({"tcm": 0.9}))
        dw.save(self.home, prefs)
        back = dw.load(self.home)
        self.assertFalse(back.auto)
        self.assertAlmostEqual(back.values["tcm"], 0.9)

    def test_adapt_job_respects_manual_mode(self) -> None:
        """手动模式下自适应绝不碰用户设置（勾选 AI 时才动）。"""
        dw.save(self.home, dw.WeightPrefs(auto=False, values=dw.sanitize({"tcm": 0.5})))
        before = dw.load(self.home).values["tcm"]
        dw._adapt_job(self.home, ["tcm"])
        self.assertEqual(dw.load(self.home).values["tcm"], before)

    def test_adapt_job_adjusts_in_auto_mode(self) -> None:
        dw.save(self.home, dw.WeightPrefs(auto=True, values=dw.sanitize({"tcm": 0.5})))
        dw._adapt_job(self.home, ["tcm"])
        self.assertGreater(dw.load(self.home).values["tcm"], 0.5)


if __name__ == "__main__":
    unittest.main()
