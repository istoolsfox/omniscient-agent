"""0001 初始建表：pgvector 扩展 + 全部核心表

Revision ID: 0001_init
Revises:
Create Date: 2026-08-10
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0001_init"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # pgvector 扩展（向量检索依赖，须在建表前创建）
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # 使用 ORM metadata 直接建表，保证与 models.py 完全一致
    from app.db import Base
    import app.models  # noqa: F401

    Base.metadata.create_all(bind=op.get_bind())

    # 核心索引
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_entries_user_key "
        "ON memory_entries (user_id, key) WHERE valid_to IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_game_events_user_ts ON game_events (user_id, ts)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_location_events_user_ts ON location_events (user_id, ts)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_messages_session_id ON messages (session_id, id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_daily_notes_user_date ON daily_notes (user_id, date)"
    )


def downgrade() -> None:
    from app.db import Base

    Base.metadata.drop_all(bind=op.get_bind())
