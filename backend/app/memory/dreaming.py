"""Dreaming 反思合并：工作层 → 核心层的唯一写入者。

对应《记忆系统设计方案.md》第 5 节：
① 收集候选：近期工作层事件
② 确定性门控：来源可信度×0.4 + 出现次数×0.3 + 情感强度×0.2 + 新颖度×0.1，
   低于阈值丢弃；ephemeral 结构性排除
③ LLM 合并：去重、取代、压缩，输出核心层草案
④ 校验：不超预算、格式合法 → 原子替换；否则回退为只追加
⑤ 写 changelog（dreaming_logs）
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.llm import LLMClient
from app.memory.core import count_tokens, format_entry, get_active_entries
from app.models import DailyNote, DreamingLog, MemoryEntry, Message

logger = logging.getLogger(__name__)
settings = get_settings()
llm = LLMClient()

# 确定性门控权重
W_SOURCE = 0.4
W_FREQ = 0.3
W_EMOTION = 0.2
W_NOVELTY = 0.1
GATE_THRESHOLD = 0.35

# 来源可信度
SOURCE_TRUST = {
    "user_stated": 1.0,
    "behavioral": 0.7,
    "inferred": 0.5,
    "ephemeral": 0.1,  # 临时情绪：结构性低权重
}

DREAMING_PROMPT = """你是一个记忆提炼助手。从用户的聊天消息中提炼值得长期记住的用户画像条目，输出 JSON 数组，格式：
[{"key": "类别.名称", "content": "一句话描述", "category": "身份特质|价值观|关系图谱|生活模式|成长轨迹|当前状态", "origin": "user_stated|behavioral|inferred"}]

规则：
1. 只提炼稳定、长期的信息（价值观、习惯、关系、人生阶段），忽略一次性闲聊
2. 用户明确说的话 → user_stated；从行为推断 → behavioral；你的推测 → inferred
3. 合并重复信息，内容精炼为一句
4. 如果没有任何值得记住的信息，输出 []
只输出 JSON，不要其他文字。"""


def _recent_user_messages(db: Session, user_id: int, since: datetime, limit: int = 50) -> list[Message]:
    stmt = (
        select(Message)
        .join(Message.session)
        .where(Message.session.has(user_id=user_id), Message.role == "user", Message.created_at >= since)
        .order_by(Message.created_at.desc())
        .limit(limit)
    )
    return list(db.scalars(stmt).all())


def _emotion_score(text: str) -> float:
    """简单情感强度启发式：感叹号/强烈语气词越多越高。"""
    score = 0.0
    if "！" in text or "!" in text:
        score += 0.4
    for w in ("非常", "特别", "太", "超级", "很", "绝对", "再也不", "死", "爱", "恨"):
        if w in text:
            score += 0.2
    return min(score, 1.0)


def _gate_score(origin: str, freq: int, emotion: float, novelty: float) -> float:
    """确定性门控打分。"""
    return (
        SOURCE_TRUST.get(origin, 0.5) * W_SOURCE
        + min(freq / 3.0, 1.0) * W_FREQ
        + emotion * W_EMOTION
        + novelty * W_NOVELTY
    )


def _candidate_messages(db: Session, user_id: int) -> list[Message]:
    """① 收集候选：近 7 天未被 Dreaming 覆盖的用户消息。"""
    since = datetime.now(timezone.utc) - timedelta(days=7)
    last_log = (
        db.query(DreamingLog)
        .filter(DreamingLog.user_id == user_id)
        .order_by(DreamingLog.sweep_at.desc())
        .first()
    )
    if last_log is not None:
        since = max(since, last_log.sweep_at - timedelta(hours=1))
    return _recent_user_messages(db, user_id, since)


def _merge_entries(db: Session, user_id: int, draft: list[dict]) -> list[str]:
    """③④ 合并写入核心层：同 key 更新、新 key 新增、容量强制。返回变更的 key 列表。"""
    changed: list[str] = []
    existing = {e.key: e for e in get_active_entries(db, user_id)}

    for item in draft:
        key = item.get("key", "").strip()
        content = item.get("content", "").strip()
        category = item.get("category", "身份特质")
        origin = item.get("origin", "inferred")
        if not key or not content:
            continue

        old = existing.get(key)
        if old is not None:
            # 取代归档（保留变化历史 → 趋势数据）
            if old.content != content:
                old.valid_to = datetime.now(timezone.utc)
                old.superseded_by = key
                db.add(
                    MemoryEntry(
                        user_id=user_id,
                        key=key,
                        content=content,
                        category=category,
                        origin=origin,
                        confidence=min(old.confidence + 0.1, 1.0),
                        evidence_ref=f"dreaming:{datetime.now(timezone.utc).date()}",
                    )
                )
                changed.append(key)
        else:
            db.add(
                MemoryEntry(
                    user_id=user_id,
                    key=key,
                    content=content,
                    category=category,
                    origin=origin,
                    confidence=0.6 if origin == "user_stated" else 0.4,
                    evidence_ref=f"dreaming:{datetime.now(timezone.utc).date()}",
                )
            )
            changed.append(key)

    db.flush()

    # 容量强制：核心层总 token 超过预算 → 裁掉置信度最低的条目
    active = get_active_entries(db, user_id)
    total_tokens = sum(count_tokens(format_entry(e)) for e in active)
    if total_tokens > settings.core_budget_tokens:
        active.sort(key=lambda e: (e.confidence, e.created_at))
        over = total_tokens - settings.core_budget_tokens
        for e in active:
            if over <= 0:
                break
            over -= count_tokens(format_entry(e))
            e.valid_to = datetime.now(timezone.utc)
            e.superseded_by = "__pruned__"
            changed.append(f"{e.key}(pruned)")

    db.commit()
    return changed


def run_dreaming(db: Session, user_id: int) -> DreamingLog | None:
    """执行一次 Dreaming 合并。无 API key 时降级：仅门控记录，不生成新条目。"""
    candidates = _candidate_messages(db, user_id)
    if not candidates:
        logger.info("dreaming: 无候选消息，跳过")
        return None

    # ② 确定性门控：预筛 + 频率统计
    freq: dict[str, int] = {}
    for m in candidates:
        for w in ("喜欢", "讨厌", "觉得", "认为", "希望", "打算", "是", "在"):
            if w in m.content:
                freq[w] = freq.get(w, 0) + 1
    max_freq = max(freq.values()) if freq else 1

    gated = []
    for m in candidates:
        origin = "user_stated"  # 用户亲自说的话，默认最高可信
        novelty = 1.0 if m.created_at >= datetime.now(timezone.utc) - timedelta(days=1) else 0.5
        score = _gate_score(origin, freq.get("是", 1) / max_freq + 1, _emotion_score(m.content), novelty)
        if score >= GATE_THRESHOLD:
            gated.append(m.content)
    if not gated:
        logger.info("dreaming: 门控后无候选")
        return None

    # ③ LLM 合并（无 key 降级：跳过生成，仅记录日志）
    if not llm.client.api_key or llm.client.api_key.startswith("sk-你的"):
        log = DreamingLog(
            user_id=user_id,
            changed_keys=[],
            summary=f"无 API key，Dreaming 降级跳过。候选 {len(gated)} 条消息，门控通过。",
        )
        db.add(log)
        db.commit()
        logger.warning("dreaming: 未配置 DEEPSEEK_API_KEY，降级跳过")
        return log

    try:
        resp = llm.chat(
            [
                {"role": "system", "content": DREAMING_PROMPT},
                {"role": "user", "content": "\n---\n".join(f"[{i+1}] {t}" for i, t in enumerate(gated[:30]))},
            ],
            temperature=0.2,
            max_tokens=800,
        )
        draft = json.loads(resp.strip().removeprefix("```json").removesuffix("```").strip())
        if not isinstance(draft, list):
            raise ValueError("LLM 输出不是数组")
    except Exception as e:
        logger.warning("dreaming: LLM 合并失败，回退为只追加日志: %s", e)
        log = DreamingLog(user_id=user_id, changed_keys=[], summary=f"LLM 合并失败: {e}")
        db.add(log)
        db.commit()
        return log

    changed = _merge_entries(db, user_id, draft)
    log = DreamingLog(
        user_id=user_id,
        changed_keys=changed,
        summary=f"从 {len(gated)} 条候选提炼出 {len(draft)} 条草案，变更 {len(changed)} 个 key",
    )
    db.add(log)
    db.commit()
    logger.info("dreaming: 完成，变更 %s", changed)
    return log
