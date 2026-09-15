"""每日心情报到——用户自评的情绪时间序列（区别于 mood.py 里 ohmo 自己的情绪）。

产品逻辑：感知层有作息/位置/关系阶段，唯独缺"情绪的时间维度"。
用户每天一键报到（6 个 emoji 快选 + 可选一句话），落 PG mood_logs 表：
- 前端画 14 天心情曲线（Russell 环状模型的 valence 横轴）；
- 连续 3 次报到都是负效价时，主动关怀自动转柔（proactive.py 注入语气提示，
  只轻声陪着，不追问不说教）。

坐标系沿用 mood.describe() 的 Russell 环状模型（docs/MOOD_CIRCUMPLEX.md），
emoji 预设即环状模型上的固定采样点。

PG 未配置时端点层返回 503（与位置感知同策略）；查询函数失败静默返回空。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from config import now_local, today_local

# emoji → (key, 中文名, valence, energy)：在环状模型上均匀取 6 个代表点
PRESETS: dict[str, dict[str, Any]] = {
    "great":     {"emoji": "😄", "label": "开心", "valence": 0.7, "energy": 0.8},
    "good":      {"emoji": "🙂", "label": "不错", "valence": 0.5, "energy": 0.5},
    "calm":      {"emoji": "😌", "label": "平静", "valence": 0.3, "energy": 0.2},
    "tired":     {"emoji": "😪", "label": "疲惫", "valence": -0.35, "energy": 0.15},
    "irritated": {"emoji": "😤", "label": "烦躁", "valence": -0.6, "energy": 0.75},
    "down":      {"emoji": "😞", "label": "低落", "valence": -0.7, "energy": 0.2},
}
DEFAULT_PRESET = "good"
NEGATIVE_VALENCE = -0.1      # valence ≤ 此值算"负效价"（与 mood.describe 的分档对齐）
LOW_STREAK_N = 3             # 连续这么多次负效价 → 关怀转柔
MAX_NOTE_LEN = 60


def _pool():
    import conversations as cv

    return cv.pool()


def _ensure_table(conn: Any) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mood_logs (
               user_id TEXT NOT NULL,
               day DATE NOT NULL,
               valence REAL NOT NULL,
               energy REAL NOT NULL,
               mood TEXT NOT NULL DEFAULT '',
               note TEXT NOT NULL DEFAULT '',
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               PRIMARY KEY (user_id, day)
           )"""
    )


def preset_of(key: str) -> dict[str, Any] | None:
    return PRESETS.get((key or "").strip())


def set_mood(user_id: str, key: str, note: str = "", *,
             now: datetime | None = None) -> dict[str, Any] | None:
    """记录/覆盖今天的心情（一天一条，重复报到即改口），返回当天记录。"""
    p = preset_of(key)
    if not p or not user_id:
        return None
    now = now or now_local()  # 业务时区的"今天"：服务器在 UTC 也不能错一天
    day = now.date()
    with _pool().connection() as conn:
        _ensure_table(conn)
        conn.execute(
            """INSERT INTO mood_logs (user_id, day, valence, energy, mood, note)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_id, day) DO UPDATE SET
                   valence = EXCLUDED.valence, energy = EXCLUDED.energy,
                   mood = EXCLUDED.mood, note = EXCLUDED.note, updated_at = now()""",
            (user_id, day, p["valence"], p["energy"], p["label"], (note or "").strip()[:MAX_NOTE_LEN]),
        )
    return {"day": day.isoformat(), "mood": p["label"], "valence": p["valence"],
            "energy": p["energy"], "note": (note or "").strip()[:MAX_NOTE_LEN]}


def _row_to_dict(r: Any) -> dict[str, Any]:
    return {
        "day": r["day"].isoformat() if hasattr(r["day"], "isoformat") else str(r["day"]),
        "valence": round(float(r["valence"]), 3),
        "energy": round(float(r["energy"]), 3),
        "mood": str(r["mood"] or ""),
        "note": str(r["note"] or ""),
    }


def recent(user_id: str, days: int = 14) -> list[dict[str, Any]]:
    """最近 N 个"有报到的日子"（旧→新），画曲线用。PG 不可用返回空表。"""
    days = max(1, min(days, 90))
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            rows = conn.execute(
                """SELECT day, valence, energy, mood, note FROM (
                       SELECT day, valence, energy, mood, note
                         FROM mood_logs WHERE user_id = %s
                        ORDER BY day DESC LIMIT %s
                   ) t ORDER BY day ASC""",
                (user_id, days),
            ).fetchall()
    except Exception:
        return []
    return [_row_to_dict(r) for r in rows]


def today_entry(user_id: str) -> dict[str, Any] | None:
    """今天是否已报到（前端"已报到"态）。"""
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            row = conn.execute(
                "SELECT day, valence, energy, mood, note FROM mood_logs WHERE user_id = %s AND day = %s",
                (user_id, today_local()),
            ).fetchone()
    except Exception:
        return None
    return _row_to_dict(row) if row else None


def is_low_streak(rows: list[dict[str, Any]], *, n: int = LOW_STREAK_N) -> bool:
    """最近 n 次**有记录**的报到是否全为负效价（纯函数，供单测）。

    只看有记录的日子：漏报不打断判断（用户低落时往往不想报到，
    "报一次丧一次"恰好是我们要捕捉的信号）。
    """
    vals = [float(r["valence"]) for r in rows if isinstance(r, dict) and "valence" in r]
    if len(vals) < n:
        return False
    return all(v <= NEGATIVE_VALENCE for v in vals[-n:])


def low_mood_streak(user_id: str, *, n: int = LOW_STREAK_N) -> bool:
    """proactive 关怀转柔的判断口：最近 n 次报到连续低落。不可用返回 False。"""
    try:
        rows = _recent_raw(user_id, n)
    except Exception:
        return False
    return is_low_streak(rows, n=n)


def _recent_raw(user_id: str, n: int) -> list[dict[str, Any]]:
    with _pool().connection() as conn:
        _ensure_table(conn)
        rows = conn.execute(
            """SELECT valence FROM (
                   SELECT valence FROM mood_logs WHERE user_id = %s
                    ORDER BY day DESC LIMIT %s
               ) t""",
            (user_id, n),
        ).fetchall()
    return [{"valence": float(r["valence"])} for r in rows]
