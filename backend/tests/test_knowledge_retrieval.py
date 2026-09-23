"""知识检索链路测试：切块 / 词法向量 / 索引重建 / 注入与服务集成。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

import users  # noqa: E402

_DOC_TCM = """---
name: tcm
description: 中医知识库
---

# 中医

## 一、湿气

舌苔厚腻、身体困重、大便黏，是湿气的典型表现。祛湿要少甜少凉，动则生阳。

## 二、阳虚

怕冷、手脚凉、夜尿多，多为阳虚。晒背、艾灸、八段锦皆可温阳。
"""

_DOC_PHILO = """---
name: philosophy
description: 人生哲学
---

# 人生哲学

## 哀伤陪伴

亲人离世后的哭泣与麻木都是正常的哀伤，在"想他"和"往前走"之间摆渡即可，
没有时间表，不需要催促。

## 自由意志

相容论认为，被决定不等于被胁迫，按自己的理由行动仍然是自由。
"""


class KnowledgeRetrievalTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.kdir = Path(self.tmp.name) / "knowledge"
        (self.kdir / "tcm").mkdir(parents=True)
        (self.kdir / "philosophy" / "references").mkdir(parents=True)
        (self.kdir / "tcm" / "SKILL.md").write_text(_DOC_TCM, encoding="utf-8")
        (self.kdir / "philosophy" / "references" / "death.md").write_text(_DOC_PHILO, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _retriever(self):
        from adapters.knowledge_retriever import LocalKnowledgeRetriever

        return LocalKnowledgeRetriever(knowledge_dir=self.kdir, index_dir=self.kdir / "index")

    # -- 切块 ------------------------------------------------------------

    def test_chunk_markdown_strips_frontmatter_and_splits_headings(self) -> None:
        from adapters.knowledge_retriever import chunk_markdown

        chunks = chunk_markdown(_DOC_TCM)
        headings = [h for h, _ in chunks]
        self.assertEqual(len(chunks), 2, headings)
        self.assertIn("一、湿气", headings[0])
        self.assertIn("湿气", chunks[0][1])
        self.assertNotIn("name: tcm", chunks[0][1], "frontmatter 必须被剥离")

    def test_chunk_splits_long_body_at_paragraph_boundary(self) -> None:
        from adapters.knowledge_retriever import chunk_markdown

        big = "# 标题\n\n" + "\n\n".join(f"段落{i}。" + "内容" * 60 for i in range(30))
        chunks = chunk_markdown(big)
        self.assertGreater(len(chunks), 1, "超长正文必须续切")
        for _, body in chunks:
            self.assertLessEqual(len(body), 1300)

    # -- 词法检索 ----------------------------------------------------------

    def test_lexical_build_search_roundtrip(self) -> None:
        r = self._retriever()
        hits = r.search("舌苔厚腻，感觉身体困重，是不是湿气重", top_k=3)
        self.assertTrue(hits, "应有命中")
        self.assertEqual(hits[0].domain, "tcm", f"top1 应为 tcm，实际 {hits[0].doc}")
        self.assertTrue((self.kdir / "index").exists(), "词法索引应现场构建")

    def test_unrelated_query_returns_nothing_below_threshold(self) -> None:
        r = self._retriever()
        self.assertEqual(r.search("qqxx"), [], "完全无关的乱码不应命中")

    def test_domain_weights_rescore_and_exclude(self) -> None:
        """学科权重：命中的学科被压到 0 后不再出现；正常加权只重排不崩。"""
        r = self._retriever()
        # 无权重：tcm 命中（基线）
        self.assertEqual(r.search("舌苔厚腻身体困重", top_k=3)[0].domain, "tcm")
        # tcm 权重 0（相对权重 0/1）→ 该学科整体出局
        hits = r.search("舌苔厚腻身体困重", top_k=3,
                        domain_weights={"tcm": 0.0, "philosophy": 1.0})
        self.assertTrue(all(h.domain != "tcm" for h in hits), hits)
        # tcm 正常权重：仍是 top1，得分不变（effective 归一后 top=1.0）
        hits2 = r.search("舌苔厚腻身体困重", top_k=3,
                         domain_weights={"tcm": 1.0, "philosophy": 0.5})
        self.assertEqual(hits2[0].domain, "tcm")

    def test_provider_mismatch_triggers_rebuild(self) -> None:
        idx_dir = self.kdir / "index"
        idx_dir.mkdir(parents=True)
        path = idx_dir / "knowledge_index__lexical-bigram-v1.json"
        path.write_text(json.dumps({"provider": "stale-provider", "chunks": []}), encoding="utf-8")
        r = self._retriever()
        hits = r.search("怕冷手脚凉夜尿多", top_k=2)
        self.assertTrue(hits, "provider 不匹配应重建索引而不是返回空")

    # -- 注入 ------------------------------------------------------------

    def test_augment_prepends_manual_and_hits(self) -> None:
        from core.ports import KnowledgeHit
        from services import knowledge_context

        class FakeRetriever:
            def search(self, query, top_k=3, domain_weights=None):
                return [KnowledgeHit("tcm", "tcm/SKILL.md", "一、湿气", 0.9, "舌苔厚是湿气。")]

        text = "用户原话"
        out = knowledge_context.augment(text, query="最近舌苔厚腻身体重怎么办", retriever=FakeRetriever())
        self.assertTrue(out.startswith("【系统内部参考资料"))
        self.assertIn("行为手册", out)
        self.assertIn("舌苔厚是湿气", out)
        self.assertTrue(out.endswith("【参考资料结束】\n" + text))

    def test_augment_passes_weights_and_adapts(self) -> None:
        """user_home 给定时：权重传入检索，auto 模式下按命中学科触发自适应。"""
        import tempfile as _tf
        from services import knowledge_context

        seen: dict = {}

        class Recording:
            def search(self, query, top_k=3, domain_weights=None):
                seen["weights"] = domain_weights
                from core.ports import KnowledgeHit
                return [KnowledgeHit("tcm", "tcm/SKILL.md", "湿气", 0.9, "舌苔厚是湿气。")]

        orig_adapt = knowledge_context.dw.adapt_async
        adapted: list = []
        knowledge_context.dw.adapt_async = lambda home, domains: adapted.append(domains)
        try:
            with _tf.TemporaryDirectory() as td:
                out = knowledge_context.augment(
                    "用户原话", query="最近舌苔厚腻身体困重怎么办",
                    retriever=Recording(), user_home=Path(td))
        finally:
            knowledge_context.dw.adapt_async = orig_adapt
        self.assertIn("舌苔厚是湿气", out)
        self.assertIsNotNone(seen["weights"], "相对权重必须传给检索器")
        self.assertEqual(seen["weights"].get("tcm"), 1.0, "默认全员 0.5 归一后 tcm=1.0")
        self.assertEqual(adapted, [["tcm"]], "auto 缺省开启，命中后必须触发自适应")

    def test_augment_degrades_silently(self) -> None:
        from services import knowledge_context

        class Broken:
            def search(self, query, top_k=3, domain_weights=None):
                raise RuntimeError("boom")

        class Empty:
            def search(self, query, top_k=3, domain_weights=None):
                return []

        text = "用户原话"
        # 检索器抛异常 → 降级为仅注入手册，聊天不受影响
        out_broken = knowledge_context.augment(text, query="一句话足够长触发检索", retriever=Broken())
        self.assertIn("行为手册", out_broken)
        self.assertNotIn(" boom", out_broken)
        # 功能整体关闭（retriever=None）→ 原样返回
        self.assertEqual(
            knowledge_context.augment(text, query="一句话足够长触发检索", retriever=None), text)
        # 功能开启但无命中 → 手册仍然常驻（危机红线不依赖检索命中）
        out = knowledge_context.augment(text, query="一句话足够长触发检索", retriever=Empty())
        self.assertIn("行为手册", out)
        self.assertTrue(out.endswith("【参考资料结束】\n" + text))
        # 短消息不做检索，但手册常驻
        out_short = knowledge_context.augment(text, query="嗯嗯", retriever=Empty())
        self.assertIn("行为手册", out_short)


class KnowledgeServiceIntegrationTestCase(unittest.TestCase):
    """服务集成：注入后的 prompt 必须包含手册与命中，原消息保持完整。"""

    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory()
        cls.tmp = tmp
        cls.root = Path(tmp.name)
        users.OMNISCIENT_ROOT = cls.root
        users.REGISTRY_PATH = cls.root / "users.json"
        import os

        os.environ["OHMO_BIN"] = str(cls.root / "nonexistent-ohmo")
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        # 决策/情绪后台 API 不可达 → 快速失败
        os.environ["DEEPSEEK_BASE_URL"] = "http://127.0.0.1:1"
        # 情绪更新后台线程与临时沙箱清理赛跑 → 集成测试里直接短路（patch 必须还原）
        import mood as _mood

        cls._orig_update_async = _mood.update_async
        _mood.update_async = lambda *a, **k: None
        # 知识权重自适应同理：auto 命中会起线程写临时沙箱
        import domain_weights as _dw

        cls._orig_adapt_async = _dw.adapt_async
        _dw.adapt_async = lambda *a, **k: None

    @classmethod
    def tearDownClass(cls) -> None:
        import mood as _mood
        import domain_weights as _dw

        _mood.update_async = cls._orig_update_async
        _dw.adapt_async = cls._orig_adapt_async
        cls.tmp.cleanup()

    def test_chat_prompt_contains_knowledge_block(self) -> None:
        from core.ports import KnowledgeHit
        from multi_user import MultiUserChatService

        captured: dict[str, str] = {}

        class CaptureGateway:
            def generate_reply(self, prompt, *, cont, user):
                captured["prompt"] = prompt
                return True, "好的"

        class FakeRetriever:
            def search(self, query, top_k=3, domain_weights=None):
                return [KnowledgeHit("psychology", "psychology/SKILL.md", "情绪急救", 0.9, "先接住，再给方法。")]

        svc = MultiUserChatService(
            api_key="sk-test", gateway=CaptureGateway(), knowledge_retriever=FakeRetriever())
        alice = users.create_user("alice-knowledge")
        r = svc.chat(alice, "最近总是焦虑得睡不着，总觉得要出事，怎么办")
        self.assertTrue(r["ok"], r)
        self.assertIn("【系统内部参考资料", captured["prompt"])
        self.assertIn("行为手册", captured["prompt"])
        self.assertIn("先接住，再给方法", captured["prompt"])
        self.assertIn("最近总是焦虑得睡不着", captured["prompt"], "用户原话必须保留")

    def test_knowledge_disabled_keeps_prompt_clean(self) -> None:
        from multi_user import MultiUserChatService

        captured: dict[str, str] = {}

        class CaptureGateway:
            def generate_reply(self, prompt, *, cont, user):
                captured["prompt"] = prompt
                return True, "好的"

        svc = MultiUserChatService(
            api_key="sk-test", gateway=CaptureGateway(), knowledge_enabled=False)
        alice = users.create_user("bob-knowledge")
        svc.chat(alice, "最近总是焦虑得睡不着，总觉得要出事，怎么办")
        self.assertNotIn("【系统内部参考资料", captured["prompt"])


    def test_semantic_empty_or_short_embedding_response(self) -> None:
        """回归：embeddings 接口返回空 data / 条数不符必须抛 EmbeddingUnavailable
        （检索路径可据此降级词法）——旧版 vecs[0] 直接 IndexError 裸崩、
        zip 静默截断让缺向量的 chunk 落库后才 KeyError。"""
        from adapters.knowledge_retriever import EmbeddingUnavailable, OpenAICompatEmbedder

        class _Resp:
            data = []  # 空 data

        class _Embeddings:
            def create(self, **kw):  # noqa: ANN001
                return _Resp()

        class _Client:
            embeddings = _Embeddings()

        emb = OpenAICompatEmbedder.__new__(OpenAICompatEmbedder)  # 绕过 __init__（不建 OpenAI client）
        emb._model, emb._expect_dim, emb._client = "m", 0, _Client()
        with self.assertRaises(EmbeddingUnavailable):
            emb.embed_batch(["文本"])

        class _Resp2:
            class _Item:
                index = 0
                embedding = [0.1, 0.2]
            data = [_Item()]  # 请求 2 条只回 1 条

        class _Embeddings2:
            def create(self, **kw):  # noqa: ANN001
                return _Resp2()

        class _Client2:
            embeddings = _Embeddings2()

        emb2 = OpenAICompatEmbedder.__new__(OpenAICompatEmbedder)
        emb2._model, emb2._expect_dim, emb2._client = "m", 2, _Client2()
        with self.assertRaises(EmbeddingUnavailable):
            emb2.embed_batch(["文本一", "文本二"])


if __name__ == "__main__":
    unittest.main()
