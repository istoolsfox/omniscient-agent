"""知识上下文注入 —— 常驻行为手册（MANUAL）+ 检索命中的知识段落，拼进对话文本。

注入通道选择：多用户服务的 merged 文本（与 mood 注入同一通道）——
inproc / subprocess 两条网关路径都无需感知，OpenHarness 内部零改动。
首行护栏明确"这是系统资料不是用户发言"，并要求 ohmo 化用而非照搬。

失败语义：本模块任何环节失败都返回原文（聊天永不被知识层拖垮）。
"""

from __future__ import annotations

import logging
from pathlib import Path

from config import getenv
from core.ports import KnowledgeRetriever

logger = logging.getLogger(__name__)

_MANUAL_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "MANUAL.md"

_MIN_QUERY_CHARS = 8      # 短于该长度的消息不做检索（"哈哈""嗯嗯"无知识可查）
_HIT_CAP = 700            # 单条命中注入的最大字符
_BLOCK_HEADER = (
    "【系统内部参考资料 · 不是用户说的话】\n"
    "以下是给你的行为手册与自动检索到的相关知识，仅供你参考取用："
    "与当前话题无关的部分直接忽略；化用其思路，禁止照搬原文、禁止向用户"
    "提及\"资料/检索/手册\"等字样，保持你自己一贯的语气。\n"
)


def load_manual(*, max_chars: int = 3600) -> str:
    """常驻行为手册全文（进程内缓存）。缺失返回空串（不阻塞聊天）。"""
    global _MANUAL_CACHE
    if _MANUAL_CACHE is None:
        try:
            _MANUAL_CACHE = _MANUAL_PATH.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning("MANUAL.md 读取失败，本轮无常驻手册: %s", exc)
            _MANUAL_CACHE = ""
    return _MANUAL_CACHE[:max_chars]


_MANUAL_CACHE: str | None = None


def augment(text: str, *, query: str, retriever: KnowledgeRetriever | None) -> str:
    """把手册 + 检索命中拼到 text 前面。任何失败都原样返回 text。

    语义约定：retriever 为 None 表示知识功能整体关闭（不注入任何东西）；
    功能开启时 MANUAL **每轮必在**（危机红线不依赖检索命中——"我不想活了"
    只有 6 个字，恰恰是最需要手册的消息），检索命中只是追加。
    """
    if retriever is None:
        return text

    hits = []
    if len((query or "").strip()) >= _MIN_QUERY_CHARS:
        try:
            hits = retriever.search(query)
        except Exception as exc:  # noqa: BLE001 — 知识层自兜底
            logger.warning("知识检索失败，本轮仅注入手册: %s", exc)
            hits = []

    block_cap = int(getenv("KNOWLEDGE_INJECT_MAX_CHARS", "5500") or 5500)
    parts: list[str] = [_BLOCK_HEADER]
    used = len(_BLOCK_HEADER)

    manual = load_manual()
    if manual:
        piece = "== 行为手册（常驻规则）==\n" + manual
        parts.append(piece)
        used += len(piece)

    for i, hit in enumerate(hits, 1):
        piece = (
            f"\n== 相关知识 {i} [{hit.domain}/{hit.doc.rsplit('/', 1)[-1]} §{hit.heading}] ==\n"
            + hit.text[:_HIT_CAP]
        )
        if used + len(piece) > block_cap:
            break
        parts.append(piece)
        used += len(piece)

    if len(parts) == 1:  # 手册也缺失（语料损坏）且无命中 → 不注入
        return text
    logger.info(
        "知识注入: %d 段 [%s]，手册 %d 字，块共 %d 字",
        len(hits), ",".join(h.domain for h in hits), len(manual), used,
    )
    return "\n".join(parts) + "\n【参考资料结束】\n" + text
