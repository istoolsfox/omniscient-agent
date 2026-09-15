"""用户事件记忆——"事件型主动关怀"的数据层。

用户聊天里提到的未来事件（"下周三面试""周末搬家""带我妈复查"）由沉淀管线
（services/sediment.py）提取成 {text, date} 写入 PG user_events 表；
proactive 守护（proactive.py）每天在两处时机各提醒一次：
- 前一晚 20:00 后 → "明天要面试，早点休息"（reminded_eve）
- 当天任意允许时段 → "今天面试，加油"（reminded_day）

护栏：同 (user, text, date) 唯一去重；已提醒/已完成不再提醒；
日期已过自动标记 done，"快要发生的事"列表永远干净。

PG 未配置时所有函数静默返回空/False——事件关怀是增强项，
绝不拖垮沉淀与调度主链路（调用方无需判空）。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from config import today_local

# 提醒策略参数
EVE_AFTER_HOUR = 20.0        # 前一晚从这个小时起可以"明天加油"
MAX_HORIZON_DAYS = 90        # 提取时只认未来 90 天内的事件（防 LLM 幻觉出远期日期）
MAX_TEXT_LEN = 60


def _pool():
    """复用 conversations 的连接池；未配置 DATABASE_URL 抛 RuntimeError。"""
    import conversations as cv

    return cv.pool()


def _ensure_table(conn: Any) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS user_events (
               id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
               user_id TEXT NOT NULL,
               event_text TEXT NOT NULL,
               event_date DATE NOT NULL,
               reminded_eve BOOLEAN NOT NULL DEFAULT FALSE,
               reminded_day BOOLEAN NOT NULL DEFAULT FALSE,
               done BOOLEAN NOT NULL DEFAULT FALSE,
               source TEXT NOT NULL DEFAULT 'sediment',
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               UNIQUE (user_id, event_text, event_date)
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_events ON user_events(user_id, event_date)"
    )


def sanitize_event(raw: dict[str, Any], today: date) -> dict[str, str] | None:
    """LLM 产出的事件 → 干净的 {text, date_iso}；不合理返回 None（纯函数，供单测）。"""
    if not isinstance(raw, dict):
        return None
    text = str(raw.get("text") or "").strip()
    if not text or len(text) > MAX_TEXT_LEN:
        return None
    if "\n" in text:
        return None
    raw_date = str(raw.get("date") or "").strip()
    try:
        event_date = date.fromisoformat(raw_date[:10])
    except ValueError:
        return None
    if event_date < today or event_date > today + timedelta(days=MAX_HORIZON_DAYS):
        return None
    return {"text": text, "date": event_date.isoformat()}


def add_events(user_id: str, events: list[dict[str, Any]], *,
               today: date | None = None, source: str = "sediment") -> int:
    """批量写入事件（UNIQUE 去重，重复的静默跳过），返回真正新增的条数。"""
    today = today or today_local()
    clean = [e for e in (sanitize_event(ev, today) for ev in events) if e]
    if not user_id or not clean:
        return 0
    added = 0
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            for e in clean:
                cur = conn.execute(
                    """INSERT INTO user_events (user_id, event_text, event_date, source)
                       VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (user_id, e["text"], e["date"], source),
                )
                added += cur.rowcount
    except Exception:
        return added  # PG 故障：已写入的保留，失败的不阻塞沉淀
    return added


def pick_due(user_id: str | None, now: datetime) -> tuple[int, str, str] | None:
    """挑一条"到点该提醒"的事件，返回 (id, kind, text)；没有/不可用返回 None。

    kind: "day"（当天事件，全天可提）优先于 "eve"（明天事件，EVE_AFTER_HOUR 后）。
    顺手把过期事件标记 done，保持列表干净（一次短连接完成，失败静默）。
    """
    if not user_id:
        return None
    today = now.date()
    tomorrow = today + timedelta(days=1)
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            conn.execute(
                "UPDATE user_events SET done = TRUE WHERE user_id = %s AND event_date < %s AND NOT done",
                (user_id, today),
            )
            row = conn.execute(
                """SELECT id, event_text FROM user_events
                    WHERE user_id = %s AND event_date = %s
                      AND NOT reminded_day AND NOT done
                    ORDER BY id LIMIT 1""",
                (user_id, today),
            ).fetchone()
            if row:
                return int(row["id"]), "day", str(row["event_text"])
            if now.hour + now.minute / 60.0 >= EVE_AFTER_HOUR:
                row = conn.execute(
                    """SELECT id, event_text FROM user_events
                        WHERE user_id = %s AND event_date = %s
                          AND NOT reminded_eve AND NOT done
                        ORDER BY id LIMIT 1""",
                    (user_id, tomorrow),
                ).fetchone()
                if row:
                    return int(row["id"]), "eve", str(row["event_text"])
    except Exception:
        return None
    return None


def mark_reminded(user_id: str | None, event_id: int, kind: str) -> None:
    """把事件标记为对应档已提醒（kind: day/eve）；失败静默——最多重提一次，无害。"""
    if not user_id or not event_id:
        return
    col = "reminded_day" if kind == "day" else "reminded_eve"
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            conn.execute(
                f"UPDATE user_events SET {col} = TRUE WHERE id = %s AND user_id = %s",
                (event_id, user_id),
            )
    except Exception:
        pass


def upcoming(user_id: str, *, today: date | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """还没完结的未来事件（透明面板"快要发生的事"）。PG 不可用返回空表。"""
    today = today or today_local()
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            rows = conn.execute(
                """SELECT id, event_text, event_date, reminded_eve, reminded_day
                     FROM user_events
                    WHERE user_id = %s AND NOT done AND event_date >= %s
                    ORDER BY event_date, id LIMIT %s""",
                (user_id, today, max(1, min(limit, 50))),
            ).fetchall()
    except Exception:
        return []
    return [
        {
            "id": int(r["id"]),
            "text": str(r["event_text"]),
            "date": r["event_date"].isoformat() if hasattr(r["event_date"], "isoformat") else str(r["event_date"]),
            "remindedEve": bool(r["reminded_eve"]),
            "remindedDay": bool(r["reminded_day"]),
        }
        for r in rows
    ]


def finish(user_id: str, event_id: int) -> bool:
    """用户确认事件完成/取消（透明面板的"完事了"按钮）。"""
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            cur = conn.execute(
                "UPDATE user_events SET done = TRUE WHERE id = %s AND user_id = %s",
                (event_id, user_id),
            )
    except Exception:
        return False
    return cur.rowcount > 0
