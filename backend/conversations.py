"""会话存储层（PostgreSQL）——ChatGPT 式多会话 + 自动总结沉淀。

职责边界：
- 纯数据访问：会话/消息的 CRUD、上下文拼装、摘要与事实沉淀的落库。
- 不含 LLM 调用：摘要/事实提取的 prompt 组装在 server.py 的沉淀任务里完成，
  结果通过 :func:`update_summary` / :func:`remember_facts` 写回。

表结构见仓库根 schema.sql（conversations / messages）。

配置（backend/.env 或环境变量）：
- DATABASE_URL：必填，如 postgresql://user:pass@localhost:5432/ohmo
- SEDIMENT_EVERY_USER_MSGS：默认 4，每 N 条用户消息触发一次后台沉淀
- CONTEXT_RECENT_MESSAGES：默认 12，发给模型的最近消息条数
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

_pool: ConnectionPool | None = None
_pool_lock = threading.Lock()

VALID_ROLES = ("user", "assistant", "nudge")


def _dsn() -> str:
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("DATABASE_URL 未配置（backend/.env），无法使用 PostgreSQL 会话存储")
    return dsn


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = ConnectionPool(
                    _dsn(), min_size=1, max_size=8, open=True,
                    kwargs={"row_factory": dict_row, "autocommit": True},
                )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


# ---------------- 数据结构 ----------------

@dataclass(frozen=True)
class ConversationRow:
    id: str
    user_id: str
    title: str
    summary: str
    msg_count: int

    def to_dict(self, *, preview: str | None = None) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "msgCount": self.msg_count,
            "summaryPresent": bool(self.summary),
        }
        if preview is not None:
            d["preview"] = preview
        return d


# ---------------- 会话 CRUD ----------------

def create_conversation(user_id: str, title: str = "新对话") -> ConversationRow:
    with pool().connection() as conn:
        row = conn.execute(
            "INSERT INTO conversations (user_id, title) VALUES (%s, %s) RETURNING *",
            (user_id, title),
        ).fetchone()
    return ConversationRow(row["id"], row["user_id"], row["title"], row["summary"], row["msg_count"])


def list_conversations(user_id: str, limit: int = 100) -> list[dict[str, Any]]:
    """按最近活跃排序；附带最后一条消息预览。只看自己的（越权天然隔离）。"""
    limit = max(1, min(limit, 200))
    with pool().connection() as conn:
        rows = conn.execute(
            """
            SELECT c.id, c.user_id, c.title, c.msg_count, c.updated_at,
                   (SELECT m.content FROM messages m
                     WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS preview
              FROM conversations c
             WHERE c.user_id = %s
             ORDER BY c.updated_at DESC
             LIMIT %s
            """,
            (user_id, limit),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = ConversationRow(r["id"], r["user_id"], r["title"], "", r["msg_count"]).to_dict(
            preview=(r.get("preview") or "")[:80]
        )
        item["updatedAt"] = _utc(r["updated_at"])
        out.append(item)
    return out


def get_conversation(conv_id: str, user_id: str) -> ConversationRow | None:
    """带 user_id 校验——别人的会话等于不存在。"""
    with pool().connection() as conn:
        row = conn.execute(
            "SELECT * FROM conversations WHERE id = %s AND user_id = %s", (conv_id, user_id)
        ).fetchone()
    if row is None:
        return None
    return ConversationRow(row["id"], row["user_id"], row["title"], row["summary"], row["msg_count"])


def rename_conversation(conv_id: str, user_id: str, title: str) -> bool:
    title = title.strip()[:60]
    if not title:
        return False
    with pool().connection() as conn:
        cur = conn.execute(
            "UPDATE conversations SET title = %s, updated_at = now() WHERE id = %s AND user_id = %s",
            (title, conv_id, user_id),
        )
    return cur.rowcount > 0


def delete_conversation(conv_id: str, user_id: str) -> bool:
    with pool().connection() as conn:
        cur = conn.execute(
            "DELETE FROM conversations WHERE id = %s AND user_id = %s", (conv_id, user_id)
        )
    return cur.rowcount > 0


# ---------------- 消息 ----------------

def append_message(conv_id: str, role: str, content: str, model: str | None = None) -> int:
    """写入一条消息并同步会话计数与活跃时间。返回新消息 id。

    原子性：INSERT + UPDATE 同事务提交（autocommit 关闭再显式 commit）。
    """
    if role not in VALID_ROLES:
        raise ValueError(f"非法角色: {role!r}")
    content = content.strip()
    if not content:
        raise ValueError("空消息不落库")
    with pool().connection() as conn:
        conn.autocommit = False
        try:
            msg_row = conn.execute(
                "INSERT INTO messages (conversation_id, role, content, model) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                (conv_id, role, content[:20000], model),
            ).fetchone()
            conn.execute(
                """UPDATE conversations
                      SET msg_count = msg_count + 1, updated_at = now()
                    WHERE id = %s""",
                (conv_id,),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True
    return int(msg_row["id"])


def get_messages(conv_id: str, user_id: str, limit: int = 500) -> list[dict[str, Any]] | None:
    """返回会话全部消息（正序）。会话不存在/越权 → None。"""
    if get_conversation(conv_id, user_id) is None:
        return None
    limit = max(1, min(limit, 2000))
    with pool().connection() as conn:
        rows = conn.execute(
            """SELECT id, role, content, model, created_at
                 FROM messages WHERE conversation_id = %s ORDER BY id LIMIT %s""",
            (conv_id, limit),
        ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "role": r["role"],
            "content": r["content"],
            "model": r["model"],
            "createdAt": _utc(r["created_at"]),
        }
        for r in rows
    ]


def recent_messages_for_context(conv_id: str, n: int | None = None) -> list[dict[str, str]]:
    """取最近 n 条（默认环境变量 CONTEXT_RECENT_MESSAGES），恢复正序，供模型上下文。"""
    n = n or int(os.environ.get("CONTEXT_RECENT_MESSAGES", "12"))
    with pool().connection() as conn:
        rows = conn.execute(
            """SELECT role, content FROM (
                     SELECT id, role, content FROM messages
                      WHERE conversation_id = %s ORDER BY id DESC LIMIT %s
               ) recent ORDER BY recent.id ASC""",
            (conv_id, n),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in rows]


# ---------------- 总结沉淀 ----------------

def user_message_count(conv_id: str) -> int:
    with pool().connection() as conn:
        row = conn.execute(
            "SELECT count(*)::int AS n FROM messages WHERE conversation_id=%s AND role='user'",
            (conv_id,),
        ).fetchone()
    return int(row["n"])


def messages_since(conv_id: str, after_msg_id: int, limit: int = 50) -> list[dict[str, str]]:
    with pool().connection() as conn:
        rows = conn.execute(
            """SELECT role, content FROM messages
                WHERE conversation_id=%s AND id > %s ORDER BY id ASC LIMIT %s""",
            (conv_id, after_msg_id, limit),
        ).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in rows]


def update_summary(conv_id: str, summary: str) -> None:
    with pool().connection() as conn:
        conn.execute(
            "UPDATE conversations SET summary=%s, updated_at=now() WHERE id=%s",
            (summary.strip()[:2000], conv_id),
        )


def remember_facts(user_id: str, facts: list[str]) -> list[str]:
    """把沉淀出的稳定事实作为候选写入记忆工作层（分层记忆体系内的 category=fact）。

    去重：同一用户下完全相同内容只存一份。返回实际新增条数。
    这里走 OpenHarness 记忆管理器（若可用）；不可用时降级直接写 memories 表。
    """
    added: list[str] = []
    if not facts:
        return added
    try:
        from users import get_user  # noqa: PLC0415 —— 局部导入：缺依赖不影响主服务
        user = get_user(user_id)
    except Exception:
        user = None

    if user is not None:
        try:
            from memory import manager as mem_manager  # noqa: PLC0415
            for fact in facts:
                ok = mem_manager.append_candidate(user.home, fact, source="conversation-sediment")
                if ok:
                    added.append(fact)
            return added
        except Exception:
            pass  # 记忆管理器接入方式不同则降级

    # 降级路径：OpenHarness 记忆目录未就绪时暂存 PostgreSQL（facts 表）
    with pool().connection() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS pending_facts (
                   id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                   user_id TEXT NOT NULL,
                   content TEXT NOT NULL,
                   created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                   UNIQUE (user_id, content)
               )"""
        )
        for fact in facts:
            cur = conn.execute(
                "INSERT INTO pending_facts (user_id, content) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                (user_id, fact[:500]),
            )
            if cur.rowcount > 0:
                added.append(fact)
    return added


def should_sediment(conv_id: str, every_n_user_msgs: int | None = None) -> bool:
    """边界条件：每 N 条用户消息整点触发。N 来自环境变量 SEDIMENT_EVERY_USER_MSGS。"""
    n = every_n_user_msgs or int(os.environ.get("SEDIMENT_EVERY_USER_MSGS", "4"))
    n = max(1, n)
    return user_message_count(conv_id) > 0 and user_message_count(conv_id) % n == 0
