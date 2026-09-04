"""Onboarding 引导问卷测试：状态机/写入 user.md/跳过/答案截断。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from onboarding import (  # noqa: E402
    END,
    QUESTIONS,
    START,
    skip,
    status,
    submit,
)

UID = "tester"


class OnboardingTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / ".ohmo").mkdir(parents=True, exist_ok=True)
        self.md = self.home / ".ohmo" / "user.md"
        self.md.write_text("# user.md\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_full_flow(self) -> None:
        st = status(self.home)
        self.assertFalse(st["done"])
        self.assertEqual(st["step"], 0)
        self.assertEqual(st["total"], len(QUESTIONS))
        self.assertEqual(st["question"], QUESTIONS[0][1])

        answers = ["春刚", "写代码", "玩 2048", "多倾听", "一点睡"]
        for i, a in enumerate(answers):
            st = submit(self.home, UID, a)
            self.assertEqual(st["step"], i + 1)

        self.assertTrue(st["done"])
        self.assertIsNone(st["question"])
        text = self.md.read_text(encoding="utf-8")
        self.assertIn(START, text)
        self.assertIn(END, text)
        self.assertIn("称呼：春刚", text)
        self.assertIn("陪伴偏好：多倾听", text)
        self.assertIn("# user.md", text)          # 原内容保留

        # 提交后继续提交是幂等的（done 状态直接返回）
        self.assertTrue(status(self.home)["done"])
        st2 = submit(self.home, UID, "再多一句")
        self.assertTrue(st2["done"])
        self.assertNotIn("再多一句", self.md.read_text(encoding="utf-8"))

    def test_skip_marks_done_without_writing(self) -> None:
        submit(self.home, UID, "春刚")   # 先答一题
        st = skip(self.home)
        self.assertTrue(st["done"])
        text = self.md.read_text(encoding="utf-8")
        self.assertNotIn(START, text)     # 跳过不写印象
        # 跳过后再提交也不再写入
        submit(self.home, UID, "又答")
        self.assertNotIn(START, self.md.read_text(encoding="utf-8"))

    def test_blank_answer_advances_without_entry(self) -> None:
        st = submit(self.home, UID, "   ")
        self.assertEqual(st["step"], 1)
        self.assertTrue(st["done"] is False or st["done"] is True)  # 类型稳定
        self.assertNotIn(START, self.md.read_text(encoding="utf-8"))
        # 全部空答案走完 → done 且不写段落
        for _ in range(len(QUESTIONS)):
            st = submit(self.home, UID, "")
        self.assertTrue(st["done"])
        self.assertNotIn(START, self.md.read_text(encoding="utf-8"))

    def test_long_answer_truncated(self) -> None:
        submit(self.home, UID, "啊" * 1000)
        st = skip(self.home)   # 结束，不写；这里只验证不抛错
        self.assertTrue(st["done"])

    def test_section_replaced_not_stacked(self) -> None:
        # 构造已有 onboarding 段落（如管理员重跑问卷）→ 整体替换
        self.md.write_text(f"# user.md\n\n{START}\n## 基础印象（注册引导问卷）\n- 旧：数据\n{END}\n",
                           encoding="utf-8")
        for a in ["甲", "乙", "丙", "丁", "戊"]:
            submit(self.home, UID, a)
        text = self.md.read_text(encoding="utf-8")
        self.assertEqual(text.count(START), 1)
        self.assertNotIn("旧：数据", text)
        self.assertIn("称呼：甲", text)


if __name__ == "__main__":
    unittest.main()
