"""memory_search：混合检索（关键词 + 语义向量 + 时间衰减）。

对应《记忆系统设计方案.md》第 7 节：
- 关键词：PostgreSQL pg_trgm（中文友好）
- 语义：pgvector 余弦相似度（需 DeepSeek embedding，无 key 时降级为纯关键词）
- 时间衰减：不同来源不同半衰期
- 两段式：search 找到候选 → get 展开细节（由调用方决定）
"""
import logging
import math
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.llm import LLMClient

logger = logging.getLogger(__name__)
settings = get_settings()

# 各来源的半衰期（天）：临时情绪 3 天、生活模式 30 天、核心特质不衰减
HALF_LIFE_DAYS = {
    "message": 30.0,      # 工作层聊天消息
    "memory": float("inf"),  # 核心画像特质不衰减
    "game": 30.0,         # 游戏行为
    "location": 14.0,     # 位置事件
    "knowledge": float("inf"),  # 知识库
}

llm = LLMClient()


def _time_decay(ts: datetime | None, half_life_days: float) -> float:
    """指数时间衰减：score × 2^(-age/half_life)。"""
    if half_life_days == float("inf") or ts is None:
        return 1.0
    age_days = max(0.0, (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds() / 86400.0)
    return math.pow(2.0, -age_days / half_life_days)


def _keyword_search(db: Session, user_id: int, query: str, top_k: int) -> list[dict]:
    """pg_trgm 关键词检索 messages 与 memory_entries。"""
    pattern = f"%{query}%"
    sql = text(
        """
        SELECT 'message' AS source, m.id, m.content, similarity(m.content, :q) AS score, m.created_at
        FROM messages m
        JOIN sessions s ON s.id = m.session_id
        WHERE s.user_id = :uid AND m.content ILIKE :pat
        UNION ALL
        SELECT 'memory' AS source, id, content, similarity(content, :q) AS score, valid_from
        FROM memory_entries
        WHERE user_id = :uid AND valid_to IS NULL AND content ILIKE :pat
        ORDER BY score DESC
        LIMIT :k
        """
    )
    rows = db.execute(sql, {"q": query, "pat": pattern, "uid": user_id, "k": top_k}).fetchall()
    return [
        {"source": r[0], "id": r[1], "content": r[2], "score": float(r[3] or 0.0), "ts": r[4]}
        for r in rows
    ]


def _vector_search(db: Session, user_id: int, query_vec: list[float], top_k: int) -> list[dict]:
    """pgvector 余弦相似度检索（需要 embedding 可用）。"""
    sql = text(
        """
        SELECT 'message' AS source, m.id, m.content, 1 - (m.embedding <=> :vec) AS score, m.created_at
        FROM messages m
        JOIN sessions s ON s.id = m.session_id
        WHERE s.user_id = :uid AND m.embedding IS NOT NULL
        ORDER BY m.embedding <=> :vec
        LIMIT :k
        """
    )
    rows = db.execute(sql, {"vec": query_vec, "uid": user_id, "k": top_k}).fetchall()
    return [
        {"source": r[0], "id": r[1], "content": r[2], "score": float(r[3] or 0.0), "ts": r[4]}
        for r in rows
    ]


def memory_search(db: Session, user_id: int, query: str, top_k: int = 5) -> list[dict]:
    """混合检索主入口：关键词 + 向量，合并去重，按 (score × 时间衰减) 排序。"""
    hits: dict[int, dict] = {}
    counter = 0

    # 1. 关键词路径（始终可用）
    for h in _keyword_search(db, user_id, query, top_k * 2):
        key = f"{h['source']}:{h['content']}"
        counter += 1
        h["_key"] = key
        h["_order"] = counter
        hits[key] = h

    # 2. 向量路径（有 API key 时）
    if llm.client.api_key and not llm.client.api_key.startswith("sk-你的"):
        try:
            vec = llm.embed([query])[0]
            for h in _vector_search(db, user_id, vec, top_k * 2):
                key = f"{h['source']}:{h['content']}"
                counter += 1
                h["_key"] = key
                h["_order"] = counter
                if key not in hits:  # 关键词已有则保留，避免重复
                    hits[key] = h
        except Exception as e:  # embedding 失败降级为纯关键词
            logger.warning("vector search failed, fallback to keyword only: %s", e)

    # 3. 合并排序：score × 时间衰减
    ranked = []
    for h in hits.values():
        decay = _time_decay(h["ts"], HALF_LIFE_DAYS.get(h["source"], 30.0))
        ranked.append(
            {
                "source": h["source"],
                "content": h["content"],
                "score": round(h["score"] * decay, 4),
                "ref": f"{h['source']}#{h['id']}",
            }
        )
    ranked.sort(key=lambda x: x["score"], reverse=True)
    return ranked[:top_k]
