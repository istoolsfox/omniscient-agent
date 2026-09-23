"""拟人化感知层（awareness）——作息 / 位置 / 关系阶段。

纯业务规则，时钟与输入都由入参注入，方便单测。供 proactive 与 chat 微调语气。

三块能力：
- 作息感知   : 从会话活跃时间推断起床/入睡窗口，判断当前是否深夜、用户是否偏夜猫。
- 位置感知   : 从对话沉淀事实里抓取位置关键词（在家/公司/出差/旅行→location 标签）。
- 关系阶段   : 由相处天数、对话频率、主动/亲密度信号推出亲密阶段，影响称呼与语气。

配置（backend/.env）：
- AWARENESS_LATE_HOUR_CUTOFF：默认 1.0，凌晨这个时点仍在活跃 = 偏夜猫
- RELATION_MILESTONES_DAYS  ：默认 36，阶段跃迁按"熟悉天数"加权
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any


def _env_float(name: str, default: float) -> float:
    """坏配置回退默认值：模块导入期绝不能因环境变量炸掉。"""
    raw = os.environ.get(name, "")
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


LATE_CUTOFF = _env_float("AWARENESS_LATE_HOUR_CUTOFF", 1.0)
MILESTONES_DAYS = _env_float("RELATION_MILESTONES_DAYS", 36)

# 常见位置标记：口语 vs 结构化标签
LOCATION_MARKERS: dict[str, list[str]] = {
    "home": ["在家", "家里", "下班回家", "到家了", "周末在家"],
    "work": ["在公司", "上班", "工位", "办公室", "加班"],
    "travel": ["出差", "外地", "酒店", "住酒店", "在外地"],
}


# ---------------- 作息感知 ----------------

def wake_window(activity_hours: list[float], now: datetime) -> dict[str, Any]:
    """由历史活跃小时推断作息的醒着窗口。

    activity_hours : int 0-23 的用户活跃小时（越集中越可信）。
    返回 {night_owl, awake_now, window}；跨零点的夜猫窗口 end < start
    （如 (22.0, 2.0) 表示 22:00→次日 02:00）。
    """
    if not activity_hours:
        return {"night_owl": False, "awake_now": True, "window": (7.0, 23.0)}

    # 夜猫判定：深夜/凌晨仍有显著活跃
    night_owl = any(h < LATE_CUTOFF or h >= 22.0 for h in activity_hours)

    start = float(min(activity_hours))
    end = float(max(activity_hours)) + 1.0
    hour = float(now.hour)

    if night_owl and start < 6.0 and max(activity_hours) >= 22.0:
        # 凌晨仍活跃的夜猫：醒窗从前夜 22 点跨零点到"最后凌晨活跃+1"，
        # 两侧同判（旧版把 start 抬到 22 又只判 start <= h < end，凌晨必漏）
        start = 22.0
        end = max(h for h in activity_hours if h < 6.0) + 1.0
        awake_now = hour >= start or hour < end
    else:
        awake_now = start <= hour < max(end, start + 1.0)

    return {"night_owl": night_owl, "awake_now": awake_now, "window": (start, max(end, start + 1.0))}


# ---------------- 位置感知 ----------------

def current_location(context_texts: list[str]) -> dict[str, Any]:
    """从对话/沉淀文本里识别当前位置。

    返回 {location: 'home'|'work'|'travel'|None, evidence}.
    """
    for ctx in context_texts:
        low = (ctx or "").lower()
        for loc, markers in LOCATION_MARKERS.items():
            for m in markers:
                if m in low:
                    return {"location": loc, "evidence": m}
    return {"location": None, "evidence": None}


def infer_place(summary: dict[str, Any], latest: str | None = None) -> dict[str, Any]:
    """由位置事件摘要（locations.place_summary 输出）推断当前场所。

    纯函数：夜间频次最高的网格 ≈ 家，工作日白天最高 ≈ 公司/常在地；
    当前网格等于其一 → home/work，有数据但不匹配 → out，无数据 → None。

    summary: {night: {grid: n}, work: {grid: n}, labels: {grid: label}}
    latest: 最近一次上报的网格（None 则取 summary['latest']）。
    """
    night = summary.get("night") or {}
    work = summary.get("work") or {}
    labels = summary.get("labels") or {}
    cur = latest if latest is not None else summary.get("latest")

    def top(counter: dict[str, int]) -> str | None:
        if not counter:
            return None
        best = max(counter.items(), key=lambda kv: kv[1])
        return best[0] if best[1] >= 2 else None  # 至少出现 2 个独立小时才可信

    home_grid = top(night)
    work_grid = top(work)
    if not work_grid and home_grid:
        work_grid = home_grid  # 事件太少时工作时段先归到常在地

    if not cur:
        return {"place": None, "label": None, "home_grid": home_grid, "work_grid": work_grid}
    if cur == home_grid:
        place = "home"
    elif cur == work_grid:
        place = "work"
    else:
        place = "out"
    return {
        "place": place,
        "label": labels.get(cur) or None,
        "home_grid": home_grid,
        "work_grid": work_grid,
    }


# ---------------- 关系阶段 ----------------

STAGES = [
    ("初识", 0, 0.0),
    ("熟悉", 1, 0.6),
    ("亲密", 2, 1.1),
    ("默契", 3, 1.45),
]


def relationship_stage(
    first_seen: datetime | None,
    total_messages: int,
    proactive_received: int,
    now: datetime,
) -> dict[str, Any]:
    """推出关系阶段。

    first_seen       : 首次相识时间（None -> 首日）。
    total_messages   : 累计对话消息数（亲密度）。
    proactive_received : 主动关怀条数（双向信号）。
    """
    if first_seen is None:
        days = 0.0
    else:
        days = max(0.0, (now - first_seen).total_seconds() / 86400.0)

    # 亲密度分：消息数（日志）+ 双向互动（主动关怀）+ 相处时长
    # 可达性约束：三项封顶加权和必须 >「默契」阈值，否则最高阶段永远到不了
    # （曾因上限和 1.556 < 阈值 1.6，长期重度用户被永久卡在"亲密"）。
    # 封顶和 = 1.4*0.55 + 1.2*0.28 + 1.6*0.3 = 1.586 > 1.45，test_stage_reachable 钉住。
    intimacy = (
        min(total_messages / 250.0, 1.4) * 0.55
        + min(proactive_received / 12.0, 1.2) * 0.28
        + min(days / MILESTONES_DAYS, 1.6) * 0.3
    )

    stage = STAGES[0]
    for name, idx, threshold in STAGES:
        if intimacy >= threshold:
            stage = name
    return {"stage": stage, "intimacy": round(intimacy, 2), "days": round(days, 1)}


def stage_address(stage: str) -> str:
    """按关系阶段选用不同称呼（拟人化落点）。"""
    return {"初识": "你好", "熟悉": "嗨", "亲密": "嘿", "默契": ""}.get(stage, "")


def stage_tone(stage: str) -> str:
    """按阶段微调回复温度（写入 system prompt 的语气词）。"""
    return {
        "初识": "客气、保持距离，说话礼貌",
        "熟悉": "自然放松，可以开点玩笑",
        "亲密": "亲切随意，像老朋友",
        "默契": "不用说太多废话，直接点他心里那句",
    }.get(stage, "自然")


if __name__ == "__main__":
    # 快速自检
    now = datetime.now()
    print("作息(深夜活跃):", wake_window([0, 1, 23, 22], now))
    print("位置(出差):", current_location(["我明天要去深圳出差，住酒店"]))
    print("关系阶段:", relationship_stage(datetime.now() - timedelta(days=60), 300, 8, now))
