"""ORM 模型：对应《记忆系统设计方案.md》第 9 节数据模型草案。"""
from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import JSON, Date, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config import get_settings
from app.db import Base

settings = get_settings()


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    nickname: Mapped[str] = mapped_column(String(64), default="用户")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    profiles: Mapped[list["UserProfile"]] = relationship(back_populates="user")
    memories: Mapped[list["MemoryEntry"]] = relationship(back_populates="user")


class UserProfile(Base):
    """用户画像版本：核心层快照，每版一行。"""

    __tablename__ = "user_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    version: Mapped[int] = mapped_column(Integer, default=1)
    profile: Mapped[dict] = mapped_column(JSON)  # {category: [entries]}
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="profiles")


class MemoryEntry(Base):
    """核心记忆条目：带元数据，支持取代归档与趋势分析。"""

    __tablename__ = "memory_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    key: Mapped[str] = mapped_column(String(128))  # 规范 key，取代时用
    content: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(32))  # 身份特质/价值观/关系图谱/生活模式/成长轨迹/当前状态
    origin: Mapped[str] = mapped_column(String(16), default="inferred")  # user_stated/behavioral/inferred/ephemeral
    confidence: Mapped[float] = mapped_column(Float, default=0.5)
    evidence_ref: Mapped[str | None] = mapped_column(Text, nullable=True)  # 证据指针 → 工作层
    embedding: Mapped[list[float] | None] = mapped_column(Vector(settings.embedding_dim), nullable=True)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # 被取代时填
    superseded_by: Mapped[str | None] = mapped_column(String(128), nullable=True)  # 取代它的 key
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="memories")


class ChatSession(Base):
    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    context_meta: Mapped[dict] = mapped_column(JSON, default=dict)

    messages: Mapped[list["Message"]] = relationship(back_populates="session")


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id"))
    role: Mapped[str] = mapped_column(String(16))  # user / assistant / system
    content: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(settings.embedding_dim), nullable=True)
    raw_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    session: Mapped[ChatSession] = relationship(back_populates="messages")


class GameEvent(Base):
    """游戏行为事件：统一 Schema，source + node_id + action + payload。"""

    __tablename__ = "game_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    source: Mapped[str] = mapped_column(String(32))  # game:chess / game:monopoly / ...
    node_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LocationEvent(Base):
    """位置事件：坐标 + 场所类型推断。"""

    __tablename__ = "location_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    place_type: Mapped[str | None] = mapped_column(String(32), nullable=True)  # office/cafe/gym/...
    source: Mapped[str] = mapped_column(String(32), default="manual")
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DailyNote(Base):
    """每日摘要：Dreaming 的原料。"""

    __tablename__ = "daily_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    date: Mapped[Date] = mapped_column(Date)
    summary: Mapped[str] = mapped_column(Text)
    raw_refs: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KnowledgeDoc(Base):
    __tablename__ = "knowledge_docs"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(256))
    subject: Mapped[str] = mapped_column(String(32))  # 心理学/医学/玄学/本地生活/...
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    chunks: Mapped[list["KnowledgeChunk"]] = relationship(back_populates="doc")


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(primary_key=True)
    doc_id: Mapped[int] = mapped_column(ForeignKey("knowledge_docs.id"))
    chunk_text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(Vector(settings.embedding_dim))
    subject: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    doc: Mapped[KnowledgeDoc] = relationship(back_populates="chunks")


class DreamingLog(Base):
    """Dreaming 合并日志（DREAMS.md 的落库版）。"""

    __tablename__ = "dreaming_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    sweep_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    changed_keys: Mapped[list] = mapped_column(JSON, default=list)
    summary: Mapped[str] = mapped_column(Text)
