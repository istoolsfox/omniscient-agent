"""0002 检索支撑：pg_trgm 扩展 + messages/memory_entries 增加 embedding 列与索引

Revision ID: 0002_search
Revises: 0001_init
Create Date: 2026-08-10
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

from app.config import get_settings

revision: str = "0002_search"
down_revision: Union[str, None] = "0001_init"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

settings = get_settings()


def upgrade() -> None:
    # 中文友好的模糊检索扩展
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    # embedding 列（向量检索，可为空：无 API key 时降级为纯关键词检索）
    op.add_column("messages", sa.Column("embedding", Vector(settings.embedding_dim), nullable=True))
    op.add_column("memory_entries", sa.Column("embedding", Vector(settings.embedding_dim), nullable=True))

    # 关键词检索索引（trigram GIN）
    op.execute("CREATE INDEX IF NOT EXISTS ix_messages_trgm ON messages USING gin (content gin_trgm_ops)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_memory_trgm ON memory_entries USING gin (content gin_trgm_ops)")

    # 向量检索索引（HNSW 余弦）
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_messages_embedding "
        "ON messages USING hnsw (embedding vector_cosine_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_memory_embedding "
        "ON memory_entries USING hnsw (embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_memory_embedding")
    op.execute("DROP INDEX IF EXISTS ix_messages_embedding")
    op.execute("DROP INDEX IF EXISTS ix_memory_trgm")
    op.execute("DROP INDEX IF EXISTS ix_messages_trgm")
    op.drop_column("memory_entries", "embedding")
    op.drop_column("messages", "embedding")
