"""知识检索适配器 —— core.ports.KnowledgeRetriever 的实现。

两层知识架构的检索层（skill 渐进加载退役，原因：
1. inproc 主路径 enable_tools=False，skill 工具根本不可调（知识从未到达模型）；
2. 实测模型自主选 skill 41% 漏调、26% 多调/调偏（见 docs/KNOWLEDGE_RAG.md）；
3. 整文件注入 60% 以上是噪音，且学科孤岛接不住跨域问题）。

管线：语料（backend/knowledge/**/*.md）→ 按标题切块 → 向量化 → 索引 JSON
     → 查询向量 → 余弦 top-k → KnowledgeHit。

Provider（EMBEDDING_PROVIDER，缺省 auto）：
- auto：EMBEDDING_BASE_URL/API_KEY/MODEL 齐备 → 语义检索（任何 OpenAI 兼容
  /embeddings 端点：百炼 text-embedding-v3、火山 doubao-embedding、硅基流动
  bge-m3、本地 Ollama/LM Studio）；否则 → 词法检索。
- 词法（lexical）：字符 bigram+unigram 稀疏向量，纯标准库、零网络、毫秒级——
  中文口语与书面语的公共字词仍能对上，是无 key 配置时的可用底座。
- 索引按 provider 分文件；运行期语义索引缺失/查询失败自动降级词法（词法索引
  缺失现场重建，秒级）。语义索引重建只走 CLI（build_index.py），绝不在
  请求线程里做几百次 API 调用。
- 语料哈希按进程缓存：语料在本服务运行期内视为静态（部署即重启），
  改语料后重建索引请跑 build_index.py --force 或重启服务。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
from pathlib import Path
from typing import Any

from config import getenv, knowledge_root
from core.ports import KnowledgeHit

logger = logging.getLogger(__name__)

KNOWLEDGE_DIR = knowledge_root()
INDEX_DIR = KNOWLEDGE_DIR / "index"

# 语料范围：全部 Markdown；MANUAL.md 走常驻注入，不进检索库。
_MANUAL_NAME = "MANUAL.md"
_MAX_CHUNK_CHARS = 1100    # 单块正文上限（超出按空行段落续切）
_MIN_CHUNK_CHARS = 24      # 碎块（目录式一行标题等）不入库
_EMBED_TEXT_CAP = 1600     # 参与向量化的文本上限（正文可更长，向量只看前段）
_BATCH = 16                # 语义 provider 单次请求条数


# ---------------------------------------------------------------------------
# 切块
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.*)$")


def chunk_markdown(text: str) -> list[tuple[str, str]]:
    """把一份 Markdown 切成 (标题面包屑, 正文) 列表。

    规则：每个标题开启新块；正文按空行段落累积，超过 _MAX_CHUNK_CHARS 时
    在段落边界续切（表格/代码块整行不拆）。frontmatter 剥离。
    """
    lines = _strip_frontmatter(text).splitlines()
    chunks: list[tuple[str, str]] = []
    heading = ""
    body: list[str] = []

    def flush() -> None:
        buf: list[str] = []
        count = 0
        for para in _split_paragraphs(body):
            para_len = len(para)
            if buf and count + para_len > _MAX_CHUNK_CHARS:
                _emit(chunks, heading, buf)
                buf, count = [], 0
            buf.append(para)
            count += para_len
        if buf:
            _emit(chunks, heading, buf)
        body.clear()

    for line in lines:
        m = _HEADING_RE.match(line)
        if m:
            flush()
            depth, title = len(m.group(1)), m.group(2).strip()
            base = heading.split(" > ")[0] if heading else ""
            heading = title if (depth <= 2 or not base) else f"{base} > {title}"
            continue
        body.append(line)
    flush()
    return chunks


def _strip_frontmatter(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":  # 首行恰为分隔符才算 frontmatter（"---" 水平线不算）
        parts = text.split("---", 2)
        if len(parts) == 3:
            return parts[2].lstrip("\n")
    return text


def _split_paragraphs(body: list[str]) -> list[str]:
    paras: list[str] = []
    buf: list[str] = []
    for line in body:
        if not line.strip() and buf:
            paras.append("\n".join(buf).strip("\n"))
            buf = []
        else:
            buf.append(line)
    if buf:
        paras.append("\n".join(buf).strip("\n"))
    return [p for p in paras if p.strip()]


def _emit(chunks: list[tuple[str, str]], heading: str, paras: list[str]) -> None:
    text = "\n\n".join(paras).strip()
    if len(text) >= _MIN_CHUNK_CHARS:
        chunks.append((heading, text))


def iter_corpus(knowledge_dir: Path = KNOWLEDGE_DIR) -> list[tuple[Path, str]]:
    """全部入库文档：(路径, 内容)，按路径排序保证哈希稳定。"""
    items: list[tuple[Path, str]] = []
    for path in sorted(knowledge_dir.rglob("*.md")):
        rel = path.relative_to(knowledge_dir).as_posix()
        if rel == _MANUAL_NAME or rel.startswith("index/"):
            continue
        try:
            items.append((path, path.read_text(encoding="utf-8")))
        except OSError as exc:
            logger.warning("知识语料读取失败，跳过 %s: %s", rel, exc)
    return items


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------

class EmbeddingUnavailable(RuntimeError):
    """嵌入 provider 不可用（未配置/网络失败），调用方降级词法。"""


class LexicalEmbedder:
    """字符 bigram+unigram 稀疏向量。确定性、无状态、零依赖。

    name 进入索引元数据：provider 换代时旧索引自动失效重建。
    """

    name = "lexical-bigram-v1"
    dim = 0  # 稀疏，dim 无意义

    _WORD_RE = re.compile(r"[0-9a-zA-Z\u4e00-\u9fff]+")

    def embed_batch(self, texts: list[str]) -> list[dict[str, float]]:
        return [self._one(t) for t in texts]

    def _one(self, text: str) -> dict[str, float]:
        vec: dict[str, float] = {}
        for run in self._WORD_RE.findall(text.lower()):
            for i in range(len(run)):
                vec[run[i]] = vec.get(run[i], 0.0) + 0.5
                if i + 1 < len(run):
                    bigram = run[i : i + 2]
                    vec[bigram] = vec.get(bigram, 0.0) + 1.0
        norm = math.sqrt(sum(w * w for w in vec.values())) or 1.0
        return {k: w / norm for k, w in vec.items()}


class OpenAICompatEmbedder:
    """OpenAI 兼容 /embeddings 端点的稠密向量（openai SDK，栈内已有依赖）。"""

    def __init__(self, base_url: str, api_key: str, model: str,
                 dim: int = 0, timeout: float = 15.0) -> None:
        self._model = model
        self._expect_dim = dim
        self.name = f"openai-compat:{model}"
        from openai import OpenAI

        self._client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=2)

    @property
    def dim(self) -> int:
        return self._expect_dim

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        clipped = [t[:_EMBED_TEXT_CAP] for t in texts]
        resp = self._client.embeddings.create(model=self._model, input=clipped)
        vecs = [item.embedding for item in sorted(resp.data, key=lambda d: d.index)]
        # 空 data 是上游异常形态（非本地错误），归一抛 EmbeddingUnavailable：
        # 检索路径能据此降级词法，裸 IndexError 只会让调用方整体崩掉
        if not vecs:
            raise EmbeddingUnavailable("embeddings 接口返回空 data")
        if len(vecs) != len(clipped):
            raise EmbeddingUnavailable(
                f"embeddings 返回条数不符：请求 {len(clipped)}，实际 {len(vecs)}")
        if self._expect_dim and len(vecs[0]) != self._expect_dim:
            raise EmbeddingUnavailable(
                f"embedding 维度不符：期望 {self._expect_dim}，实际 {len(vecs[0])}（检查 EMBEDDING_DIM）")
        if not self._expect_dim:
            self._expect_dim = len(vecs[0])
        return [self._normalize(v) for v in vecs]

    @staticmethod
    def _normalize(vec: list[float]) -> list[float]:
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return [x / norm for x in vec]


def _env_int(name: str, default: int) -> int:
    raw = getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        logger.warning("环境变量 %s=%r 不是整数，使用默认 %d", name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        logger.warning("环境变量 %s=%r 不是数字，使用默认 %s", name, raw, default)
        return default


def make_embedder() -> tuple[Any, str]:
    """按配置产出 (embedder, 模式)。模式：semantic / lexical。

    auto 缺配置静默落词法（无 key 是正常形态，不是错误）；
    仅当显式 semantic 而配置缺失时抛 EmbeddingUnavailable。
    """
    mode = getenv("EMBEDDING_PROVIDER", "auto").lower()
    base_url = getenv("EMBEDDING_BASE_URL")
    api_key = getenv("EMBEDDING_API_KEY")
    model = getenv("EMBEDDING_MODEL")
    if mode in ("auto", "semantic") and base_url and api_key and model:
        dim = _env_int("EMBEDDING_DIM", 0)
        timeout = _env_float("EMBEDDING_TIMEOUT", 15.0)
        embedder: Any = OpenAICompatEmbedder(base_url, api_key, model, dim, timeout)
        return embedder, "semantic"
    if mode == "semantic":
        raise EmbeddingUnavailable("EMBEDDING_PROVIDER=semantic 但 EMBEDDING_BASE_URL/API_KEY/MODEL 未配齐")
    return LexicalEmbedder(), "lexical"


# ---------------------------------------------------------------------------
# 索引
# ---------------------------------------------------------------------------

def corpus_hash(corpus: list[tuple[Path, str]], root: Path) -> str:
    """语料指纹：用相对路径而非文件名——目录改名（保序）也要让索引失效。"""
    h = hashlib.sha256()
    for path, text in corpus:
        h.update(path.relative_to(root).as_posix().encode())
        h.update(hashlib.sha256(text.encode()).digest())
    return h.hexdigest()[:16]


def build_index(knowledge_dir: Path, embedder: Any, out_path: Path,
                corpus: list[tuple[Path, str]] | None = None) -> dict[str, Any]:
    """切块 → 向量化 → 写索引（原子替换）。返回索引元数据。"""
    corpus = corpus if corpus is not None else iter_corpus(knowledge_dir)
    entries: list[dict[str, Any]] = []
    for path, text in corpus:
        rel = path.relative_to(knowledge_dir).as_posix()
        domain = rel.split("/", 1)[0] if "/" in rel else ""
        for heading, body in chunk_markdown(text):
            entries.append({
                "domain": domain,
                "doc": rel,
                "heading": heading,
                "text": body,
                "embed": f"{heading}\n{body}"[:_EMBED_TEXT_CAP],
            })
    if not entries:
        raise RuntimeError(f"知识语料为空：{knowledge_dir}")

    vectors: list[Any] = []
    for i in range(0, len(entries), _BATCH):
        batch = [e["embed"] for e in entries[i : i + _BATCH]]
        vectors.extend(embedder.embed_batch(batch))
        if i + _BATCH < len(entries):
            time.sleep(0.05)  # 语义 provider 轻微限速；词法无感

    # 条数不符宁可整轮失败也不静默截断：zip 会悄悄丢掉尾部条目，
    # 缺向量的 chunk 落库后在检索打分处才 KeyError（更难排查）
    if len(vectors) != len(entries):
        raise EmbeddingUnavailable(
            f"embedding 返回条数不符：语料 {len(entries)} 块，返回 {len(vectors)} 条向量")

    dense = isinstance(vectors[0], list)
    for entry, vec in zip(entries, vectors):
        entry.pop("embed")
        if dense:
            entry["vec"] = [round(x, 4) for x in vec]
        else:
            entry["sparse"] = {k: round(v, 4) for k, v in vec.items() if abs(v) > 1e-4}

    index = {
        "provider": embedder.name,
        "mode": "dense" if dense else "sparse",
        "dim": getattr(embedder, "dim", 0) or 0,
        "corpus_hash": corpus_hash(corpus, knowledge_dir),
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "chunks": entries,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    import os

    tmp = out_path.with_name(f"{out_path.name}.{os.getpid()}.tmp")  # 唯一临时名：多进程并发重建不互踩
    tmp.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    tmp.replace(out_path)
    return index


# ---------------------------------------------------------------------------
# 检索器
# ---------------------------------------------------------------------------

class LocalKnowledgeRetriever:
    """本地知识检索器（core.ports.KnowledgeRetriever）。

    - 懒加载 + 线程安全；语义索引缺失/查询失败自动降级词法；
    - 词法索引缺失现场重建（秒级）；语义索引只加载（重建走 CLI）；
    - search 返回空列表表示"本轮无知识注入"，聊天主链路不受影响。
    """

    def __init__(self, knowledge_dir: Path = KNOWLEDGE_DIR, index_dir: Path = INDEX_DIR) -> None:
        self._dir = knowledge_dir
        self._index_dir = index_dir
        self._lock = threading.Lock()
        self._index: dict[str, Any] | None = None
        self._embedder: Any = None
        self._hash: str | None = None
        self._mode_pref = getenv("EMBEDDING_PROVIDER", "auto").lower()

    # -- 工厂 ------------------------------------------------------------

    @classmethod
    def open(cls) -> "LocalKnowledgeRetriever | None":
        """KNOWLEDGE_RETRIEVAL=0 或语料缺失 → None（功能整体关闭）。"""
        if getenv("KNOWLEDGE_RETRIEVAL", "1").lower() in ("0", "false", "off"):
            return None
        if not (KNOWLEDGE_DIR / _MANUAL_NAME).is_file():
            logger.warning("知识语料缺失（%s），检索层关闭", KNOWLEDGE_DIR)
            return None
        return cls()

    # -- 检索 ------------------------------------------------------------

    def _min_score(self, index: dict[str, Any]) -> float:
        """阈值：空串=按 mode 取默认；显式数字（含 0）生效，坏值回退默认。

        词法默认 0.08：短口语查询对长段落做余弦天然稀释（5 个字的话术完美
        对齐也只有 ~0.15），阈值过高会把正确答案全过滤掉——宁可有界噪音
        （顶多注入 3 段弱相关文本，护栏要求 ohmo 忽略无关部分），不放走答案。
        """
        raw = getenv("KNOWLEDGE_MIN_SCORE", "").strip()
        if raw:
            try:
                return float(raw)
            except ValueError:
                logger.warning("KNOWLEDGE_MIN_SCORE=%r 不是数字，回退默认阈值", raw)
        return 0.32 if index["mode"] == "dense" else 0.08

    def search(self, query: str, top_k: int | None = None,
               domain_weights: dict[str, float] | None = None) -> list[KnowledgeHit]:
        query = (query or "").strip()
        if not query:
            return []
        # env 只在调用方未显式指定时作为缺省，并钳到 [1, 20]：旧版无条件用
        # env 覆盖调用方参数（top_k 形参名存实亡），且无上限——配 1000 会
        # 把检索结果全量注入 prompt
        if top_k is None:
            top_k = _env_int("KNOWLEDGE_TOP_K", 3)
        top_k = max(1, min(top_k, 20))
        try:
            index, embedder = self._ready()
        except Exception as exc:  # noqa: BLE001 — 知识层自兜底
            logger.warning("知识索引不可用，本轮无知识注入: %s", exc)
            return []
        if index is None:
            return []
        try:
            qvec = embedder.embed_batch([query])[0]
        except Exception as exc:  # noqa: BLE001（语义 API 瞬断等）
            # 语义查询失败不让知识整轮缺席：词法现场重打分兜底（几百块毫秒级）
            logger.warning("查询向量化失败（provider=%s），降级词法重打分: %s", embedder.name, exc)
            return self._lexical_fallback(query, index, top_k, domain_weights)
        return self._diversify(
            self._score(index, qvec, domain_weights), self._min_score(index), top_k
        )

    def _lexical_fallback(self, query: str, index: dict[str, Any], top_k: int,
                          domain_weights: dict[str, float] | None = None) -> list[KnowledgeHit]:
        """语义 API 故障时的兜底：用词法向量对索引文本现场重打分。"""
        lexical = LexicalEmbedder()
        qvec = lexical.embed_batch([query])[0]
        scored = [
            (self._cos_sparse(qvec, lexical.embed_batch([c["text"]])[0]), c)
            for c in index["chunks"]
        ]
        scored.sort(key=lambda p: p[0], reverse=True)
        scored = self._apply_weights(scored, domain_weights)
        scored.sort(key=lambda p: p[0], reverse=True)
        return self._diversify(scored, self._min_score({"mode": "sparse"}), top_k)

    @staticmethod
    def _cos_sparse(a: dict[str, float], b: dict[str, float]) -> float:
        if len(a) > len(b):
            a, b = b, a
        return sum(w * b.get(k, 0.0) for k, w in a.items())  # 两侧均已归一化

    # -- 内部 ------------------------------------------------------------

    def _ready(self) -> tuple[dict[str, Any], Any] | tuple[None, Any]:
        with self._lock:
            if self._index is not None and self._embedder is not None:
                return self._index, self._embedder

            if self._embedder is None and self._mode_pref in ("auto", "semantic"):
                try:
                    self._embedder = make_embedder()[0]
                except EmbeddingUnavailable as exc:
                    logger.warning("语义嵌入不可用，降级词法: %s", exc)
            if not isinstance(self._embedder, LexicalEmbedder) and self._embedder is not None:
                # 配置了语义 provider：只加载索引，不现场重建（重建走 CLI）
                idx = self._index_for(self._embedder, allow_build=False)
                if idx is not None:
                    self._index = idx
                    return idx, self._embedder
                logger.info("语义知识索引缺失/过期，降级词法（构建请跑 build_index.py）")

            self._embedder = LexicalEmbedder()
            idx = self._index_for(self._embedder, allow_build=True)
            if idx is None:
                return None, self._embedder
            self._index = idx
            return idx, self._embedder

    def _index_for(self, embedder: Any, *, allow_build: bool) -> dict[str, Any] | None:
        path = self._index_dir / f"knowledge_index__{provider_slug(embedder.name)}.json"
        idx = self._load_if_fresh(path, embedder)
        if idx is not None:
            return idx
        if allow_build and isinstance(embedder, LexicalEmbedder):
            logger.info("构建词法知识索引（现场，秒级）…")
            try:
                return build_index(self._dir, embedder, path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("词法索引构建失败: %s", exc)
        return None

    def _load_if_fresh(self, path: Path, embedder: Any) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            idx = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("知识索引损坏（%s）: %s", path.name, exc)
            return None
        if idx.get("provider") != embedder.name:
            return None
        # 维度漂移（同名模型换了输出维度/改了 EMBEDDING_DIM）= 换了向量空间，
        # 继续用会在错误子空间打分——视为过期
        idx_dim = int(idx.get("dim") or 0)
        emb_dim = getattr(embedder, "dim", 0) or 0
        if idx_dim and emb_dim and idx_dim != emb_dim:
            return None
        if self._hash is None:
            self._hash = corpus_hash(iter_corpus(self._dir), self._dir)
        if idx.get("corpus_hash") != self._hash:
            return None
        return idx

    @staticmethod
    def _apply_weights(scored: list[tuple[float, dict[str, Any]]],
                       domain_weights: dict[str, float] | None
                       ) -> list[tuple[float, dict[str, Any]]]:
        """把学科相对权重乘进得分；权重缺省 1.0（调用方已做过归一化）。"""
        if not domain_weights:
            return scored
        return [(score * domain_weights.get(chunk["domain"], 1.0), chunk)
                for score, chunk in scored]

    @staticmethod
    def _score(index: dict[str, Any], qvec: Any,
               domain_weights: dict[str, float] | None = None
               ) -> list[tuple[float, dict[str, Any]]]:
        dense = index["mode"] == "dense"
        scored: list[tuple[float, dict[str, Any]]] = []
        for chunk in index["chunks"]:
            if dense:
                vec = chunk["vec"]
                if len(vec) != len(qvec):
                    continue  # 维度不一致：宁缺勿错（zip 截断会算出假高分）
                score = sum(a * b for a, b in zip(qvec, vec))
            else:
                small, large = (qvec, chunk["sparse"]) if len(qvec) <= len(chunk["sparse"]) \
                    else (chunk["sparse"], qvec)
                score = sum(w * large.get(k, 0.0) for k, w in small.items())
            if domain_weights:
                score *= domain_weights.get(chunk["domain"], 1.0)
            scored.append((score, chunk))
        scored.sort(key=lambda p: p[0], reverse=True)
        return scored

    @staticmethod
    def _diversify(scored: list[tuple[float, Any]], min_score: float,
                   top_k: int) -> list[KnowledgeHit]:
        """过滤阈值 + 同文档最多 2 条（避免整页都是同一篇的相邻段落）。"""
        per_doc: dict[str, int] = {}
        hits: list[KnowledgeHit] = []
        for score, chunk in scored:
            if score < min_score:
                break
            if per_doc.get(chunk["doc"], 0) >= 2:
                continue
            per_doc[chunk["doc"]] = per_doc.get(chunk["doc"], 0) + 1
            hits.append(KnowledgeHit(
                domain=chunk["domain"], doc=chunk["doc"], heading=chunk["heading"],
                score=round(score, 4), text=chunk["text"],
            ))
            if len(hits) >= top_k:
                break
        return hits


def provider_slug(name: str) -> str:
    """provider 名 → 索引文件名片段（公共工具：CLI 建索引与检索器共用）。"""
    return re.sub(r"[^a-zA-Z0-9]+", "-", name).strip("-").lower()[:40]
