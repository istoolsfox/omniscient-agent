"""核心层：用户画像的读取、注入与预算控制。

对应《记忆系统设计方案.md》第 3 节：
- 核心层只有一个写入者（Dreaming 反思合并）
- 常驻上下文，有硬预算（CORE_BUDGET_TOKENS）
- 条目带元数据（key/category/origin/confidence/evidence_ref/valid_from/valid_to/superseded_by）
"""
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import MemoryEntry

logger = logging.getLogger(__name__)
settings = get_settings()

# 中文约 1 token ≈ 1.5 字符，用字符数近似 token 预算
_TOKEN_TO_CHARS = 1.5


def get_active_entries(db: Session, user_id: int) -> list[MemoryEntry]:
    """读取核心层活跃条目（未被取代的）。"""
    stmt = (
        select(MemoryEntry)
        .where(MemoryEntry.user_id == user_id, MemoryEntry.valid_to.is_(None))
        .order_by(MemoryEntry.confidence.desc(), MemoryEntry.created_at.desc())
    )
    return list(db.scalars(stmt).all())


def format_entry(entry: MemoryEntry) -> str:
    return f"[{entry.category}] {entry.content} (置信度{entry.confidence:.2f})"


def build_core_context(db: Session, user_id: int) -> tuple[str, int]:
    """构建核心层注入文本，受 token 预算限制。返回 (文本, 条目数)。"""
    entries = get_active_entries(db, user_id)
    budget_chars = int(settings.core_budget_tokens * _TOKEN_TO_CHARS)

    lines: list[str] = []
    used = 0
    for e in entries:
        line = format_entry(e)
        cost = len(line) + 1
        if used + cost > budget_chars and lines:
            break  # 超出预算，截断（保留已有）
        lines.append(line)
        used += cost

    if not lines:
        return "", 0
    return "【我对你的了解】\n" + "\n".join(lines), len(lines)


def count_tokens(text: str) -> int:
    """粗略估算 token 数（中文场景）。"""
    return int(len(text) / _TOKEN_TO_CHARS)
