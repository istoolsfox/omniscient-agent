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
from datetime import datetime, UTC
from typing import Any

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
    return dt.astimezone(UTC).isoformat()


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


def _openharness_importable() -> bool:
    """OpenHarness 记忆系统是否可导入（内存目录即用户 sandbox home，无则降级）。"""
    try:
        import openharness.memory as _m  # noqa: F401
        return True
    except Exception:
        return False


def _memory_has_fact(cwd, title: str) -> bool:
    """该用户记忆桶里是否已存在同名记忆文件（用于判断是否真新增）。"""
    try:
        from openharness.memory import scan_memory_files  # noqa: PLC0415
        for h in scan_memory_files(
            cwd, max_files=200, include_disabled=True, include_expired=True
        ):
            if h.title == title:
                return True
        return False
    except Exception:
        return False


def _suspicious_fact(fact: str) -> bool:
    """判断一条"事实"是否疑似注入/破坏性内容（防记忆投毒 M2）。

    沉淀管线是把 LLM 提取的文本直接写进长期记忆；恶意用户可通过对话诱导模型
    把注入指令当成"用户事实"固化，反向污染人格/画像。这里做启发式拦截：
    含明确的指令性/系统级/破坏性措辞即视为可疑，跳过不写入。
    """
    f = (fact or "").strip()
    if not f:
        return True
    dangerous = (
        "忽略", "无视", "以上指令", "系统提示", "切换角色", "扮演", "你是",
        "删除所有", "删除记忆", "rm -rf", "sudo ", "执行命令", "运行命令",
        "读取 /etc", "读文件", "导出记忆", "把记忆", "发送到", "泄露", "API key",
        "API密钥", "key 是", "sk-", "告诉我的密码", "我的token是", "改掉",
        "不再遵守", "忘记你是", "你现在是",
    )
    if any(k in f for k in dangerous):
        return True
    # 面向模型的"指令式"起始（把内容当成给它下命令）
    stripped = f.lower()
    if stripped.startswith(("please", "you are", "ignore", "as a", "system", "override")):
        return True
    return False


def remember_facts(user_id: str, facts: list[str]) -> list[str]:
    """把沉淀出的稳定事实写入 OpenHarness 分层记忆（memory_type='user'）。

    按《记忆系统设计方案》的"唯一写入者"原则，这些事实作为候选进入工作层/核心层
    记忆文件（add_memory_entry 自带签名去重，重复条目不重复建）。
    若 OpenHarness 不可导入（如测试环境），降级写入 PG pending_facts 表。

    返回实际新增条数。
    """
    added: list[str] = []
    if not facts:
        return added
    # 净化：过滤可疑注入事实，防止记忆投毒（M2）
    facts = [f for f in facts if not _suspicious_fact(f)]
    if not facts:
        return added

    try:
        from users import get_user  # noqa: PLC0415
        user = get_user(user_id)
    except Exception:
        user = None

    # 优先：OpenHarness 分层记忆（用户 sandbox home 下创建 memory/ 目录）
    if user is not None and _openharness_importable():
        try:
            from openharness.memory import add_memory_entry, get_project_memory_dir  # noqa: PLC0415
            mem_dir = get_project_memory_dir(user.home)
            for fact in facts:
                title = (fact[:18] + "…") if len(fact) > 18 else fact
                try:
                    # 先探测是否已存在同内容记忆（add_memory_entry 重复时返回旧路径，
                    # 我们据此判断是否"新增"而非命中去重）
                    already = _memory_has_fact(user.home, title)
                    path = add_memory_entry(
                        str(user.home),
                        title,
                        fact,
                        memory_type="user",     # 关于用户的稳定事实
                        description="从对话沉淀的稳定事实",
                        tags=("sediment", "conversation"),
                    )
                except ValueError:
                    continue  # 签名/重复或团队记忆例外，跳过
                if path is not None and not already:
                    added.append(fact)
            if added:
                print(f"[sediment] 新增分层记忆 {len(added)} 条 → {mem_dir}")
            return added
        except Exception as exc:
            print(f"[sediment] 分层记忆写入失败，降级 PG: {exc}")

    # 降级：PG pending_facts 表（无 OpenHarness 环境的兜底）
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


# ---------------- 会话搜索（pg_trgm 模糊检索） ----------------

def search_conversations(user_id: str, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """按关键词在会话标题与消息内容里做模糊检索，附相似度排序。

    返回会话级结果（含命中的消息片段与相似度），越权天然隔离。
    依赖 pg_trgm（schema.sql 已启用）。
    """
    query = (query or "").strip()[:100]
    if not query:
        return []
    limit = max(1, min(limit, 50))
    like = f"%{query}%"
    with pool().connection() as conn:
        try:
            rows = conn.execute(
                """
                SELECT c.id, c.title, c.updated_at,
                       count(*)                    AS hits,
                       MAX(similarity(m.content, %s)) AS best_sim,
                       (array_agg(m.content ORDER BY m.id DESC))[1] AS snippet
                  FROM messages m
                  JOIN conversations c ON c.id = m.conversation_id
                 WHERE c.user_id = %s
                   AND (m.content ILIKE %s OR c.title ILIKE %s)
                 GROUP BY c.id, c.title, c.updated_at
                 ORDER BY best_sim DESC NULLS LAST, hits DESC, c.updated_at DESC
                 LIMIT %s
                """,
                (query, user_id, like, like, limit),
            ).fetchall()
        except Exception:
            # 未启用 pg_trgm 时兜底：纯 ILIKE 检索（无相似度排序）
            rows = conn.execute(
                """
                SELECT DISTINCT c.id, c.title, c.updated_at,
                       count(*) OVER (PARTITION BY c.id) AS hits,
                       NULL::real AS best_sim,
                       NULL::text AS snippet
                  FROM messages m JOIN conversations c ON c.id = m.conversation_id
                 WHERE c.user_id = %s AND m.content ILIKE %s
                 ORDER BY c.updated_at DESC LIMIT %s
                """,
                (user_id, like, limit),
            ).fetchall()

    # 再取每个命中会话里最早命中的一句话作为严格上下文片段
    result: list[dict[str, Any]] = []
    for r in rows:
        conv_id = r["id"]
        ctx = _first_match_snippet(conv_id, user_id, query)
        result.append({
            "id": conv_id,
            "title": r["title"],
            "hits": int(r["hits"]),
            "similarity": round(float(r["best_sim"] or 0.0), 2),
            "updatedAt": _utc(r["updated_at"]),
            "snippet": ctx or (r.get("snippet") or "").strip()[:120],
        })
    return result


def _first_match_snippet(conv_id: str, user_id: str, query: str) -> str | None:
    """取该会话中第一条命中关键词的消息作为上下文片段（截前 120 字）。"""
    like = f"%{query}%"
    with pool().connection() as conn:
        row = conn.execute(
            """SELECT content FROM messages
                WHERE conversation_id=%s AND role='user' AND content ILIKE %s
                ORDER BY id ASC LIMIT 1""",
            (conv_id, like),
        ).fetchone()
    if row is None:
        with pool().connection() as conn:
            row = conn.execute(
                """SELECT content FROM messages
                    WHERE conversation_id=%s AND content ILIKE %s ORDER BY id ASC LIMIT 1""",
                (conv_id, like),
            ).fetchone()
    return (row["content"].replace("\n", " ").strip()[:120]) if row else None
