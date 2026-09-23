"""LLM 用量审计与聚合（PostgreSQL）。

每个后端可直接观测的 LLM 调用（回复时机决策 / 总结沉淀 / 主动关怀）落一行
`llm_usage`，记录用户、类型、模型、token 消耗、延迟、时段。管理后台据此聚合：
总览、按用户、按时段（24h 热力）、峰值（分钟/小时粒度）、趋势。

主对话（ohmo CLI subprocess）的 token 后端拿不到，故以「对话次数+基线」计入
usage_type='chat' 的行（token 置 0，仅次数/时长），保证活跃度可观测。

配置（backend/.env）：
- DATABASE_URL：复用 conversations 连接池的 DSN
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from conversations import pool


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _local_tz_sql() -> str:
    """业务时区名（SQL 聚合 AT TIME ZONE 用）。服务器 PG 会话时区不保证
    与用户时区一致——热力/趋势按业务时区分桶，与 config.now_local 同口径。"""
    from config import local_tz

    return str(local_tz())


def record_usage(
    user_id: str,
    usage_type: str,
    *,
    model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    latency_ms: int = 0,
    detail: str = "",
) -> None:
    """写入一条 LLM 用量审计。

    任何失败只告警不阻塞主流程（统计不应影响对话）。
    usage_type: decider / sediment / proactive / chat / insight / evolution
    """
    try:
        with pool().connection() as conn:
            conn.execute(
                """INSERT INTO llm_usage
                   (id, user_id, usage_type, model, prompt_tokens, completion_tokens,
                    latency_ms, detail, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())""",
                (str(uuid4()), user_id, usage_type, model,
                 int(prompt_tokens), int(completion_tokens), int(latency_ms), detail[:500]),
            )
    except Exception:
        # 统计降级：无 PG/连接失败时不阻塞主对话流程，静默忽略
        pass


# ---------------- 聚合 --------------------

def _safe_last(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def overview(*, days: int = 7) -> dict[str, Any]:
    """平台级总览：总量、总 token、活跃用户、时段热力、近 N 天趋势。"""
    days = max(1, min(days, 90))
    tz = _local_tz_sql()
    with pool().connection() as conn:
        totals = conn.execute(
            """SELECT count(*)::int AS calls,
                      COALESCE(sum(prompt_tokens),0)::bigint AS prompt,
                      COALESCE(sum(completion_tokens),0)::bigint AS completion,
                      count(DISTINCT user_id)::int AS users,
                      COALESCE(avg(latency_ms),0)::int AS avg_ms
                 FROM llm_usage WHERE created_at > now() - make_interval(days => %s)""",
            (days,),
        ).fetchone()
        # 时段热力（24 小时，跨这个时间窗）——按业务时区的小时分桶
        hourly = conn.execute(
            """SELECT extract(hour from created_at AT TIME ZONE %s)::int AS h,
                      count(*)::int AS calls,
                      COALESCE(sum(prompt_tokens+completion_tokens),0)::bigint AS tokens
                 FROM llm_usage WHERE created_at > now() - make_interval(days => %s)
                 GROUP BY 1 ORDER BY 1""",
            (tz, days),
        ).fetchall()
        # 近 N 天趋势（按天，业务时区日界）
        trend = conn.execute(
            """SELECT to_char(created_at AT TIME ZONE %s, 'YYYY-MM-DD') AS day,
                      count(*)::int AS calls,
                      COALESCE(sum(prompt_tokens+completion_tokens),0)::bigint AS tokens
                 FROM llm_usage WHERE created_at > now() - make_interval(days => %s)
                 GROUP BY 1 ORDER BY 1""",
            (tz, days),
        ).fetchall()
        # 峰值：单小时最大调用量
        peak = conn.execute(
            """SELECT max(c)::int AS max FROM (
                   SELECT date_trunc('hour', created_at) AS h, count(*)::int AS c
                     FROM llm_usage WHERE created_at > now() - make_interval(days => %s)
                    GROUP BY 1
               ) sub""",
            (days,),
        ).fetchone()

    return {
        "calls": _safe_last(totals["calls"]),
        "promptTokens": _safe_last(totals["prompt"]),
        "completionTokens": _safe_last(totals["completion"]),
        "totalTokens": _safe_last(totals["prompt"]) + _safe_last(totals["completion"]),
        "activeUsers": _safe_last(totals["users"]),
        "avgLatencyMs": _safe_last(totals["avg_ms"]),
        "peakHourlyCalls": _safe_last(peak["max"]),
        "hourly": [{"hour": int(r["h"]), "calls": _safe_last(r["calls"]), "tokens": _safe_last(r["tokens"])} for r in hourly],
        "trend": [{"day": r["day"], "calls": _safe_last(r["calls"]), "tokens": _safe_last(r["tokens"])} for r in trend],
    }


def per_user(*, days: int = 7) -> list[dict[str, Any]]:
    """按用户聚合（含对话次数、token、峰值、最近活跃）。"""
    days = max(1, min(days, 90))
    with pool().connection() as conn:
        rows = conn.execute(
            """SELECT user_id,
                      count(*)::int AS calls,
                      COALESCE(sum(prompt_tokens+completion_tokens),0)::bigint AS tokens,
                      COALESCE(avg(latency_ms),0)::int AS avg_ms,
                      max(created_at) AS last_seen
                 FROM llm_usage WHERE created_at > now() - make_interval(days => %s)
                GROUP BY user_id ORDER BY tokens DESC""",
            (days,),
        ).fetchall()
    return [
        {
            "user_id": r["user_id"],
            "calls": _safe_last(r["calls"]),
            "tokens": _safe_last(r["tokens"]),
            "avgLatencyMs": _safe_last(r["avg_ms"]),
            "lastSeen": _utc(r["last_seen"]) if r["last_seen"] else None,
        }
        for r in rows
    ]


def user_detail(user_id: str, *, days: int = 7) -> dict[str, Any]:
    """单个用户的用量详情：总量、按类型、时段热力、趋势、最近请求。"""
    days = max(1, min(days, 90))
    with pool().connection() as conn:
        totals = conn.execute(
            """SELECT count(*)::int AS calls,
                      COALESCE(sum(prompt_tokens),0)::bigint AS prompt,
                      COALESCE(sum(completion_tokens),0)::bigint AS completion,
                      COALESCE(avg(latency_ms),0)::int AS avg_ms
                 FROM llm_usage WHERE user_id=%s AND created_at > now() - make_interval(days => %s)""",
            (user_id, days),
        ).fetchone()
        by_type = conn.execute(
            """SELECT usage_type AS t, count(*)::int AS calls,
                      COALESCE(sum(prompt_tokens+completion_tokens),0)::bigint AS tokens
                 FROM llm_usage WHERE user_id=%s AND created_at > now() - make_interval(days => %s)
                GROUP BY 1 ORDER BY tokens DESC""",
            (user_id, days),
        ).fetchall()
        hourly = conn.execute(
            """SELECT extract(hour from created_at AT TIME ZONE %s)::int AS h,
                      count(*)::int AS calls,
                      COALESCE(sum(prompt_tokens+completion_tokens),0)::bigint AS tokens
                 FROM llm_usage WHERE user_id=%s AND created_at > now() - make_interval(days => %s)
                 GROUP BY 1 ORDER BY 1""",
            (_local_tz_sql(), user_id, days),
        ).fetchall()
        recent = conn.execute(
            """SELECT id, usage_type AS payload_type, model, prompt_tokens, completion_tokens,
                      latency_ms, created_at
                 FROM llm_usage WHERE user_id=%s AND created_at > now() - make_interval(days => %s)
                ORDER BY created_at DESC LIMIT 50""",
            (user_id, days),
        ).fetchall()

    return {
        "user_id": user_id,
        "calls": _safe_last(totals["calls"]),
        "promptTokens": _safe_last(totals["prompt"]),
        "completionTokens": _safe_last(totals["completion"]),
        "totalTokens": _safe_last(totals["prompt"]) + _safe_last(totals["completion"]),
        "avgLatencyMs": _safe_last(totals["avg_ms"]),
        "byType": [{"type": r["t"], "calls": _safe_last(r["calls"]), "tokens": _safe_last(r["tokens"])} for r in by_type],
        "hourly": [{"hour": int(r["h"]), "calls": _safe_last(r["calls"]), "tokens": _safe_last(r["tokens"])} for r in hourly],
        "recent": [
            {
                "type": r["payload_type"],
                "model": r["model"],
                "promptTokens": _safe_last(r["prompt_tokens"]),
                "completionTokens": _safe_last(r["completion_tokens"]),
                "latencyMs": _safe_last(r["latency_ms"]),
                "createdAt": _utc(r["created_at"]),
            }
            for r in recent
        ],
    }
