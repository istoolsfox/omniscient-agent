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


# 中文停用词（检索分词时去除，避免命中噪声）
STOPWORDS = {
    "我", "你", "他", "她", "它", "们", "的", "了", "吗", "呢", "啊", "吧", "呀",
    "什么", "怎么", "为什么", "哪些", "哪个", "怎么样", "如何",
    "最近", "上周", "以前", "之前", "说过", "聊过", "知道", "记得", "觉得", "认为",
    "喜欢", "讨厌", "这个", "那个", "一下", "一下", "可以", "应该", "可能", "想要",
    "是", "在", "有", "和", "与", "及", "或", "吗",
}


def _tokenize_cn(query: str) -> list[str]:
    """简单中文分词：去除停用词后，按剩余连续字符切词（2 字以上才保留）。"""
    cleaned = [c for c in query if c not in STOPWORDS and not c.isspace()]
    if not cleaned:
        return []
    tokens = "".join(cleaned)
    # 滑窗切词：2-gram 和 3-gram 均保留，覆盖"运动""喜欢""爬山"等词形
    grams = set()
    for n in (2, 3):
        for i in range(len(tokens) - n + 1):
            grams.add(tokens[i : i + n])
    return sorted(grams, key=len, reverse=True)


def _keyword_search(db: Session, user_id: int, query: str, top_k: int) -> list[dict]:
    """关键词检索：中文分词 → 多关键词 ILIKE 匹配 messages 与 memory_entries。

    pg_trgm 的 similarity 对中文短文本效果差（实测 <0.05），改用词条匹配：
    命中词条越多、相似度越高，得分越高。
    """
    grams = _tokenize_cn(query)
    if not grams:
        return []

    sql = text(
        """
        SELECT 'message' AS source, m.id, m.content,
               count_match * 0.6 + similarity(m.content, :q) AS score, m.created_at
        FROM messages m
        JOIN sessions s ON s.id = m.session_id
        JOIN LATERAL (
            SELECT count(*) AS count_match
            FROM unnest(ARRAY[:grams]) AS g
            WHERE m.content ILIKE '%' || g || '%'
        ) mm ON true
        WHERE s.user_id = :uid
        UNION ALL
        SELECT 'memory' AS source, id, content,
               count_match * 0.6 + similarity(content, :q) AS score, valid_from
        FROM memory_entries
        JOIN LATERAL (
            SELECT count(*) AS count_match
            FROM unnest(ARRAY[:grams]) AS g
            WHERE content ILIKE '%' || g || '%'
        ) mm ON true
        WHERE user_id = :uid AND valid_to IS NULL
        ORDER BY score DESC
        LIMIT :k
        """
    )
    rows = db.execute(
        sql,
        {"q": query, "grams": grams, "uid": user_id, "k": top_k},
    ).fetchall()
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
