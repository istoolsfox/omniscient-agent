"""Pydantic 请求 / 响应模型。"""
from datetime import datetime

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    session_id: int | None = None  # 不传则新建会话
    message: str = Field(min_length=1)


class ChatResponse(BaseModel):
    session_id: int
    reply: str
    injected_memory_count: int = 0  # 本次注入的核心画像条目数
    retrieved_memory_count: int = 0  # 本次检索到的工作层条目数


class MemoryEntryOut(BaseModel):
    id: int
    key: str
    content: str
    category: str
    origin: str
    confidence: float
    evidence_ref: str | None
    valid_from: datetime
    valid_to: datetime | None
    superseded_by: str | None


class ProfileOut(BaseModel):
    version: int
    profile: dict
    created_at: datetime


class MemorySearchRequest(BaseModel):
    query: str
    top_k: int = 5


class MemorySearchHit(BaseModel):
    source: str  # memory_entries / messages / game_events / knowledge_chunks
    content: str
    score: float
    ref: str | None = None


class MemorySearchResponse(BaseModel):
    hits: list[MemorySearchHit]
