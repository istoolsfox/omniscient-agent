"""API 路由。"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import models, schemas
from app.db import get_db
from app.llm import LLMClient
from app.memory.core import build_core_context
from app.memory.search import memory_search

logger = logging.getLogger(__name__)
router = APIRouter()

llm = LLMClient()

SYSTEM_PROMPT = (
    "你是'个人全知Agent'，一个想深入了解用户、像朋友一样和用户相处的人工智能。"
    "对话要自然、有情商、有性格，不要机械问答；该认真就认真，该俏皮就俏皮。"
    "用【我对你的了解】中的用户画像来调整你的态度："
    "画像只是参考，别把画像内容原样复述给用户；如果用户纠正了画像中的信息，记在心里。"
)


def _get_or_create_user(db: Session) -> models.User:
    """一期单用户：取第一个用户，不存在则创建。"""
    user = db.query(models.User).order_by(models.User.id).first()
    if user is None:
        user = models.User(nickname="用户")
        db.add(user)
        db.commit()
        db.refresh(user)
    return user


def _build_messages(user: models.User, db: Session, session_id: int) -> tuple[list[dict], int, int]:
    """组装发给大模型的 messages：系统提示 + 核心画像 + 相关记忆 + 本会话历史。

    返回 (messages, 注入画像条目数, 检索命中数)。
    """
    system = SYSTEM_PROMPT

    # 1. 核心层注入（常驻画像）
    core_text, core_count = build_core_context(db, user.id)
    if core_text:
        system += "\n\n" + core_text

    # 2. 按需检索工作层相关记忆（用最后一条用户消息当查询）
    retrieved = 0
    history = (
        db.query(models.Message)
        .filter(models.Message.session_id == session_id)
        .order_by(models.Message.id.desc())
        .limit(20)
        .all()
    )
    history.reverse()
    if history:
        query = history[-1].content if history[-1].role == "user" else history[-1].content
        try:
            hits = memory_search(db, user.id, query, top_k=5)
            retrieved = len(hits)
            if hits:
                memory_block = "【相关的过往记忆】\n" + "\n".join(f"- {h['content']}" for h in hits)
                system += "\n\n" + memory_block
        except Exception as e:  # 检索失败不阻塞对话
            logger.warning("memory_search failed: %s", e)

    messages = [{"role": "system", "content": system}]
    messages += [{"role": m.role, "content": m.content} for m in history]
    return messages, core_count, retrieved


@router.post("/chat", response_model=schemas.ChatResponse)
def chat(req: schemas.ChatRequest, db: Session = Depends(get_db)) -> schemas.ChatResponse:
    user = _get_or_create_user(db)

    # 1. 获取或新建会话
    if req.session_id is not None:
        session = db.get(models.ChatSession, req.session_id)
        if session is None or session.user_id != user.id:
            raise HTTPException(status_code=404, detail="会话不存在")
    else:
        session = models.ChatSession(user_id=user.id)
        db.add(session)
        db.commit()
        db.refresh(session)

    # 2. 用户消息落库
    db.add(models.Message(session_id=session.id, role="user", content=req.message))
    db.commit()

    # 3. 组装 messages（核心画像注入 + 相关记忆检索 + 历史）
    messages, core_count, retrieved_count = _build_messages(user, db, session.id)

    # 4. 调大模型
    if not llm.client.api_key or llm.client.api_key.startswith("sk-你的"):
        raise HTTPException(status_code=500, detail="未配置 DEEPSEEK_API_KEY，请在 backend/.env 中填入")
    reply = llm.chat(messages)

    # 5. 回复落库
    db.add(models.Message(session_id=session.id, role="assistant", content=reply))
    db.commit()

    return schemas.ChatResponse(
        session_id=session.id,
        reply=reply,
        injected_memory_count=core_count,
        retrieved_memory_count=retrieved_count,
    )


@router.get("/sessions/{session_id}/messages", response_model=list[dict])
def session_messages(session_id: int, db: Session = Depends(get_db)) -> list[dict]:
    rows = (
        db.query(models.Message)
        .filter(models.Message.session_id == session_id)
        .order_by(models.Message.id)
        .all()
    )
    return [{"role": m.role, "content": m.content, "created_at": m.created_at.isoformat()} for m in rows]
