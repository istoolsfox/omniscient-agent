"""后台 review 进化任务（最小版）。

对应《记忆系统设计方案.md》第 8 节：
① 取最近一段时间（上次 review 之后）的 messages + game_events
② 小模型 review："这轮对话对用户认知有什么新信息 / 改变？"
③ 产出候选记忆 → 走写入管道（低置信度进工作层，高置信度进核心层）
④ 画像变更时生成 user_profile_versions 记录 → 形成时间线

无 API key 时降级：记录日志，不做 LLM 提炼。
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.llm import LLMClient
from app.memory.dreaming import _merge_entries
from app.models import GameEvent, Message, UserProfile

logger = logging.getLogger(__name__)
settings = get_settings()
llm = LLMClient()

REVIEW_PROMPT = """你是用户洞察分析师。阅读这段对话/行为记录，找出对用户认知的新信息或变化，输出 JSON 数组：
[{"key": "类别.名称", "content": "一句话", "category": "身份特质|价值观|关系图谱|生活模式|成长轨迹|当前状态", "origin": "user_stated|behavioral|inferred"}]

规则：
1. 只输出新发现或明显的变化；已有认知且无变化的不要重复输出
2. 用户明确表达 → user_stated；行为/游戏选择推断 → behavioral；推测 → inferred
3. 内容精炼为一句；没有新信息输出 []
只输出 JSON。"""


def _since_last_review(db: Session, user_id: int) -> datetime:
    last = (
        db.query(UserProfile)
        .filter(UserProfile.user_id == user_id)
        .order_by(UserProfile.created_at.desc())
        .first()
    )
    if last is not None:
        return max(last.created_at - timedelta(hours=1), datetime.now(timezone.utc) - timedelta(days=1))
    return datetime.now(timezone.utc) - timedelta(hours=24)


def _collect_recent(db: Session, user_id: int, since: datetime) -> list[str]:
    """收集 review 素材：用户消息 + 游戏行为事件。"""
    msgs = (
        db.query(Message)
        .join(Message.session)
        .filter(Message.session.has(user_id=user_id), Message.role == "user", Message.created_at >= since)
        .order_by(Message.created_at)
        .all()
    )
    events = (
        db.query(GameEvent)
        .filter(GameEvent.user_id == user_id, GameEvent.ts >= since)
        .order_by(GameEvent.ts)
        .all()
    )
    lines = [f"[聊天] {m.content}" for m in msgs]
    lines += [f"[游戏:{e.source}] 节点={e.node_id} 动作={e.action} payload={json.dumps(e.payload, ensure_ascii=False)}" for e in events]
    return lines


def _snapshot_profile(db: Session, user_id: int) -> None:
    """④ 生成画像版本快照 → 形成时间线。"""
    from app.memory.core import get_active_entries

    entries = get_active_entries(db, user_id)
    profile: dict[str, list[str]] = {}
    for e in entries:
        profile.setdefault(e.category, []).append(e.content)

    version = 1
    last = (
        db.query(UserProfile)
        .filter(UserProfile.user_id == user_id)
        .order_by(UserProfile.version.desc())
        .first()
    )
    if last is not None:
        version = last.version + 1

    db.add(UserProfile(user_id=user_id, version=version, profile=profile))
    db.commit()


def run_review(db: Session, user_id: int) -> None:
    """执行一次后台 review。无 API key 时降级：仅记录日志。"""
    since = _since_last_review(db, user_id)
    materials = _collect_recent(db, user_id, since)
    if not materials:
        logger.info("review: 无新材料，跳过")
        return

    if not llm.client.api_key or llm.client.api_key.startswith("sk-你的"):
        logger.warning("review: 未配置 DEEPSEEK_API_KEY，降级跳过（素材 %d 条）", len(materials))
        return

    try:
        resp = llm.chat(
            [
                {"role": "system", "content": REVIEW_PROMPT},
                {"role": "user", "content": "\n".join(materials[-50:])},
            ],
            temperature=0.2,
            max_tokens=600,
        )
        draft = json.loads(resp.strip().removeprefix("```json").removesuffix("```").strip())
        if not isinstance(draft, list):
            raise ValueError("LLM 输出不是数组")
    except Exception as e:
        logger.warning("review: LLM 分析失败: %s", e)
        return

    changed = _merge_entries(db, user_id, draft)
    if changed:
        _snapshot_profile(db, user_id)
    logger.info("review: 完成，变更 %d 个 key，素材 %d 条", len(changed), len(materials))
