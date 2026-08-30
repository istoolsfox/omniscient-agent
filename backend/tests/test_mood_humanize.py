"""情绪状态机 + 回复节奏拟人 测试（纯逻辑，不依赖网络）。"""

from __future__ import annotations

import random
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import mood  # noqa: E402
from humanize import (  # noqa: E402
    CHUNK_DELAY_CAP_MS,
    THINK_DELAY_CAP_MS,
    chunk_delays_ms,
    maybe_typo,
    split_reply,
    think_delay_ms,
)
from mood import MoodState, describe, inject, load, parse_update, save, state_lock  # noqa: E402


class MoodTestCase(unittest.TestCase):
    def test_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            save(home, MoodState(valence=0.6, energy=0.8, note="项目顺利"))
            st = load(home)
            self.assertAlmostEqual(st.valence, 0.6, places=3)
            self.assertAlmostEqual(st.energy, 0.8, places=3)
            self.assertEqual(st.note, "项目顺利")

    def test_decay_half_life(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            past = datetime.now().astimezone() - timedelta(hours=12)
            save(home, MoodState(valence=0.8, energy=0.9, updated_at=past.isoformat()))
            st = load(home)
            # 12h 半衰期：valence 衰减一半，energy 向 0.5 回收一半
            self.assertAlmostEqual(st.valence, 0.4, places=2)
            self.assertAlmostEqual(st.energy, 0.7, places=2)

    def test_missing_file_neutral(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = load(Path(tmp))
            self.assertEqual(st.valence, 0.0)
            self.assertEqual(st.energy, 0.5)

    def test_naive_timestamp_does_not_crash(self) -> None:
        """回归：updated_at 为 naive 时间戳（旧格式文件）时衰减不崩、状态可读。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            past = datetime.now() - timedelta(hours=12)  # naive，无时区
            save(home, MoodState(valence=0.8, energy=0.9, updated_at=past.isoformat()))
            st = load(home)  # 不应抛 TypeError
            self.assertLessEqual(abs(st.valence), 0.8)

    def test_concurrent_saves_keep_file_valid(self) -> None:
        """并发 save：唯一 tmp 名 + 原子替换，读方永远看到完整 JSON。"""
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            threads = [
                threading.Thread(
                    target=lambda i=i: save(home, MoodState(valence=0.1 * i, energy=0.5))
                )
                for i in range(8)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            st = load(home)
            self.assertTrue(-1 <= st.valence <= 1)

    def test_state_lock_serializes_critical_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            order: list[str] = []
            import threading

            def worker(tag: str) -> None:
                with state_lock(home):
                    order.append(f"{tag}-in")
                    order.append(f"{tag}-out")

            t1 = threading.Thread(target=worker, args=("a",))
            t2 = threading.Thread(target=worker, args=("b",))
            t1.start(); t2.start()
            t1.join(); t2.join()
            # 每个worker的 in/out 必须成对相邻（无交错）
            pairs = [(order[i], order[i + 1]) for i in range(0, len(order), 2)]
            self.assertTrue(all(p[0][0] == p[1][0] for p in pairs), order)

    def test_describe_buckets(self) -> None:
        self.assertIn("挺好", describe(MoodState(valence=0.6, energy=0.8)))
        self.assertIn("低落", describe(MoodState(valence=-0.5, energy=0.3)))
        self.assertIn("平静", describe(MoodState(valence=0.0, energy=0.5)))

    def test_inject_neutral_passthrough(self) -> None:
        prompt = "你好"
        self.assertEqual(inject(prompt, MoodState()), prompt)

    def test_inject_with_mood(self) -> None:
        out = inject("你好", MoodState(valence=0.5, energy=0.8, note="刚聊开心了"))
        self.assertIn("你此刻的状态", out)
        self.assertIn("你好", out)

    def test_parse_update(self) -> None:
        st = parse_update('{"valence": 0.7, "energy": 0.9, "note": "被夸了"}', MoodState())
        self.assertAlmostEqual(st.valence, 0.7, places=3)
        st2 = parse_update("这不是JSON", MoodState(valence=0.2))
        self.assertAlmostEqual(st2.valence, 0.2, places=3)  # 解析失败保留原值
        st3 = parse_update('{"valence": 5, "energy": -1}', MoodState())  # 越界钳制
        self.assertEqual(st3.valence, 1.0)
        self.assertEqual(st3.energy, 0.0)


class HumanizeTestCase(unittest.TestCase):
    def test_short_reply_single_chunk(self) -> None:
        self.assertEqual(split_reply("好的，没问题。"), ["好的，没问题。"])

    def test_long_reply_split(self) -> None:
        text = ("第一句话，先说说今天的进展情况，整体还算顺利。第二句话，讲讲遇到的坑，配置文件路径写错导致调试了半天。"
                "第三句话，总结一下经验教训，以后动手前先看文档。第四句话，明天打算把剩下的联调做完，争取本周收尾。")
        self.assertGreater(len(text), 80)
        chunks = split_reply(text)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertLessEqual(len(chunks), 3)
        self.assertEqual("".join(chunks), text)  # 内容不丢

    def test_split_preserves_newlines(self) -> None:
        """回归：多行回复（markdown 列表）拆分后换行不能丢。"""
        text = ("看到数据了——今天上午十点开始就有记录，五子棋还跟 AI 实打实对战了几局，看来不是随便写死的。\n"
                "几个我好奇的：\n"
                "1. 五子棋的 AI 是怎么写的，传统搜索还是评估函数？\n"
                "2. 这四款游戏是统一前端框架做的，还是各自独立的？\n"
                "3. 下一步准备做啥，位置感知还是把游戏数据喂给记忆系统？慢慢说，我不急。")
        chunks = split_reply(text)
        self.assertEqual("".join(chunks), text)
        self.assertEqual(text.count("\n"), "".join(chunks).count("\n"))
        # 列表行不能被压到同一行
        self.assertTrue(any(c.count("\n") >= 2 for c in chunks))

    def test_delay_bounds(self) -> None:
        for _ in range(50):
            d = think_delay_ms("这是一条测试消息" * 10)
            self.assertGreaterEqual(d, 500)
            self.assertLessEqual(d, THINK_DELAY_CAP_MS)
        ds = chunk_delays_ms(["一", "二", "三"])
        self.assertEqual(len(ds), 2)
        for d in ds:
            self.assertGreaterEqual(d, 450)
            self.assertLessEqual(d, CHUNK_DELAY_CAP_MS)

    def test_typo_probability(self) -> None:
        chunks = ["这一段足够长可以出错的句子内容", "短的"]
        unchanged, none = maybe_typo(chunks, rng=random.Random(1), probability=0)
        self.assertEqual(unchanged, chunks)
        self.assertIsNone(none)
        for _ in range(100):
            out, fixed = maybe_typo(chunks, rng=random.Random(42), probability=1.0)
            if fixed is None:
                continue  # 没找到可交换对时原样返回
            corrections = [c for c in out if c.startswith("*打错了：")]
            self.assertEqual(len(corrections), 1)
            self.assertEqual(corrections[0], f"*打错了：{fixed}")
            typoed = [c for c in out if c != corrections[0] and c != "短的"]
            self.assertEqual(len(typoed), 1)
            self.assertNotEqual(typoed[0], fixed)  # 原句被错字版替换
            self.assertEqual(sorted(typoed[0]), sorted(fixed))  # 仅相邻对调
            break
        else:
            self.fail("probability=1.0 时 100 次都没触发错字")


if __name__ == "__main__":
    unittest.main()
