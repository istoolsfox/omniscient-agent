"""位置感知（模块六）——真实地理的位置上报与"常在地"推断。

隐私红线（对应设计承诺）：
- 默认关闭：前端不开启地理授权就不存在任何上报；
- 粗化存储：服务端收到坐标后立即四舍五入到 2 位小数（≈1.1km 网格），
  原始坐标绝不落盘、不进日志；
- 一键清除：DELETE 端点删光该用户全部位置数据。

数据形态：
- location_events：每 (用户, 网格, 日, 小时) 至多一条，体量极小；
- location_labels：网格 → 简短地名缓存（外部反地理编码只查一次，
  Nominatim 免 key；网络失败时 label 留空，不影响主流程）。

"常在地"推断（infer_place，纯函数放 awareness.py）：
- 夜间（22-6 点）最常出现的网格 → 家；
- 工作日白天（9-18 点）最常出现的网格 → 公司/常在地；
- 当前网格 == 家/公司 → home/work，否则 out。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from config import now_local

GRID_DIGITS = 2  # 2 位小数 ≈ 1.1km


def coarse_grid(lat: float, lon: float) -> str:
    """坐标 → 粗化网格标识（服务端收到坐标后的第一行代码就做这件事）。"""
    return f"{round(float(lat), GRID_DIGITS):.{GRID_DIGITS}f},{round(float(lon), GRID_DIGITS):.{GRID_DIGITS}f}"


def reverse_label(grid: str, timeout: float = 4.0) -> str:
    """网格 → 简短地名（Nominatim 免 key，失败返回空串；结果调用方负责缓存）。"""
    try:
        lat, lon = (float(p) for p in grid.split(","))
        import urllib.request

        url = (
            "https://nominatim.openstreetmap.org/reverse?format=jsonv2"
            f"&lat={lat}&lon={lon}&zoom=10&accept-language=zh-CN"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "ohmo-agent/1.0 (personal companion)"})
        import json as _json

        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
        addr = data.get("address") or {}
        parts = [addr.get(k) for k in ("city", "town", "county", "state") if addr.get(k)]
        return " ".join(dict.fromkeys(parts))[:60]
    except Exception:
        return ""


# ---------------- 存取（PG；DATABASE_URL 未配置时由端点层降级） ----------------

def record(user_id: str, lat: float, lon: float, now: datetime | None = None) -> dict[str, Any]:
    """记录一次位置上报（每网格每小时去重），返回 {grid, label}。

    时间用业务时区（now_local）：家/公司推断按"用户本地"的夜间/工作时段
    语义分桶，服务器系统时区（多为 UTC）会让它整体偏 8 小时。
    反地理编码的外部 HTTP 调用放在数据库连接之外——旧版在持有连接池
    连接期间同步调 Nominatim（最长 4s），并发首报会耗尽 8 连接池。
    """
    from conversations import pool

    now = now or now_local()
    grid = coarse_grid(lat, lon)

    # 1) 查缓存（短连接，即用即还）
    with pool().connection() as conn:
        row = conn.execute("SELECT label FROM location_labels WHERE grid=%s", (grid,)).fetchone()
    if row:
        label = row["label"]
    else:
        # 2) 缓存未命中 → 连接外做外部 HTTP，再回库写入。
        #    失败返回空串时**不写缓存**：一次网络抖动会被 ON CONFLICT 永久
        #    固化成空地名，之后每次命中缓存都不再重试
        label = reverse_label(grid)
        if label:
            with pool().connection() as conn:
                conn.execute(
                    """INSERT INTO location_labels (grid, label) VALUES (%s, %s)
                       ON CONFLICT (grid) DO NOTHING""",
                    (grid, label),
                )

    # 3) 落事件
    with pool().connection() as conn:
        conn.execute(
            """INSERT INTO location_events (user_id, grid, label, local_date, local_hour)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (user_id, grid, local_date, local_hour) DO NOTHING""",
            (user_id, grid, label, now.date(), now.hour),
        )
    return {"grid": grid, "label": label}


def hourly_grids(user_id: str, days: int = 21) -> list[dict[str, Any]]:
    """最近 N 天的位置事件（推断用原始行）。窗口起点按业务时区日界算，
    不用 SQL 的 CURRENT_DATE（那是 DB 会话时区，与 local_date 口径不一致）。"""
    from conversations import pool

    cutoff = now_local().date() - timedelta(days=max(1, days))
    with pool().connection() as conn:
        rows = conn.execute(
            """SELECT grid, label, local_date, local_hour
                 FROM location_events
                WHERE user_id=%s AND local_date >= %s
                ORDER BY local_date DESC, local_hour DESC""",
            (user_id, cutoff),
        ).fetchall()
    return rows


def purge(user_id: str) -> int:
    """删光该用户的位置数据（关闭开关时调用）。返回删除行数。"""
    from conversations import pool

    with pool().connection() as conn:
        row = conn.execute("DELETE FROM location_events WHERE user_id=%s", (user_id,))
        return getattr(row, "rowcount", 0) or 0


def place_summary(user_id: str, days: int = 21) -> dict[str, Any]:
    """聚合成 awareness.infer_place 需要的摘要：各时段网格频次。"""
    rows = hourly_grids(user_id, days)
    night: dict[str, int] = {}
    work: dict[str, int] = {}
    labels: dict[str, str] = {}
    for r in rows:
        g = r["grid"]
        labels.setdefault(g, r.get("label") or "")
        h = int(r["local_hour"])
        if h >= 22 or h < 6:
            night[g] = night.get(g, 0) + 1
        elif 9 <= h < 18:
            work[g] = work.get(g, 0) + 1
    latest = rows[0]["grid"] if rows else None
    return {"night": night, "work": work, "labels": labels, "latest": latest}
