#!/usr/bin/env python3
"""知识索引构建 CLI。

把 backend/knowledge/ 语料切块并向量化，产出 index/knowledge_index__<provider>.json。
本地（Mac）与服务器都可运行；语义 provider 需要网络，词法 provider 秒级离线完成。

用法（在 backend 目录或仓库根目录，配好 backend/.env）：
    python backend/knowledge/build_index.py                # 按当前 provider 构建一遍
    python backend/knowledge/build_index.py --provider lexical   # 强制词法
    python backend/knowledge/build_index.py --force        # 语料未变也重建
    python backend/knowledge/build_index.py --stats        # 只看切块统计
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # backend/

from adapters.knowledge_retriever import (  # noqa: E402
    EmbeddingUnavailable,
    INDEX_DIR,
    LexicalEmbedder,
    build_index,
    chunk_markdown,
    iter_corpus,
    make_embedder,
)


def _embedder_by_name(provider: str):
    if provider == "lexical":
        return LexicalEmbedder()
    if provider == "semantic":
        try:
            return make_embedder()[0]
        except EmbeddingUnavailable as exc:
            sys.exit(f"[错误] {exc}")
    try:
        return make_embedder()[0]
    except EmbeddingUnavailable as exc:
        sys.exit(f"[错误] {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="知识索引构建")
    parser.add_argument("--provider", choices=["auto", "semantic", "lexical"], default="auto")
    parser.add_argument("--force", action="store_true", help="语料未变也重建")
    parser.add_argument("--stats", action="store_true", help="只看切块统计，不写索引")
    args = parser.parse_args()

    corpus = iter_corpus()
    if not corpus:
        print(f"[错误] 语料为空")
        return 1

    total_chunks = 0
    by_domain: Counter[str] = Counter()
    root = Path(__file__).resolve().parent  # 本脚本即位于 backend/knowledge/
    for path, text in corpus:
        rel = path.relative_to(root).as_posix()
        chunks = chunk_markdown(text)
        total_chunks += len(chunks)
        by_domain[rel.split("/", 1)[0] if "/" in rel else "(根目录)"] += len(chunks)

    print(f"语料文档 {len(corpus)} 份，切块 {total_chunks} 段：")
    for domain, count in sorted(by_domain.items()):
        print(f"  {domain:<14} {count:>4} 段")

    if args.stats:
        return 0

    embedder = _embedder_by_name(args.provider)
    force = args.force
    target = INDEX_DIR / f"knowledge_index__{_provider_slug(embedder)}.json"
    if not force and target.is_file():
        import json

        existing = json.loads(target.read_text(encoding="utf-8"))
        from adapters.knowledge_retriever import corpus_hash

        if existing.get("corpus_hash") == corpus_hash(corpus):
            print(f"\n索引已是最新（{target.name}，built_at={existing.get('built_at')}），跳过。--force 可强制重建。")
            return 0

    print(f"\nprovider: {embedder.name}，写入 {target.name} …")
    index = build_index(corpus[0][0].parent, embedder, target, corpus=corpus)
    print(f"完成：{len(index['chunks'])} 段，mode={index['mode']}，hash={index['corpus_hash']}，built_at={index['built_at']}")
    return 0


def _provider_slug(embedder) -> str:
    import re

    return re.sub(r"[^a-zA-Z0-9]+", "-", embedder.name).strip("-").lower()[:40]


if __name__ == "__main__":
    sys.exit(main())
