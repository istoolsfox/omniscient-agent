"""音乐感知——"从一个人听的歌，看见他此刻的状态"（模块七）。

研究依据（2026-09 调研）：
- 口味 ↔ 人格是群体层面的弱相关（Rentfrow & Gosling 的 MUSIC 模型），
  适合润色画像、不适合贴标签——本模块不做"听歌识人"；
- **何时听什么、怎么听 ↔ 当下状态**是更强的纵向信号：听歌行为有稳定的
  个人昼夜基线，偏离基线（时段、听感、重复）本身即信息（Spotify Research
  2019；Bristol Mood Music 2025）；
- 悲伤音乐悖论（Sachs 2015 / Van den Tol）：人难过时听悲伤的歌起的是
  "确认与陪伴"作用——所以发现低沉听感时的正确姿势是"我在"，不是"开心点"。

产品形态（对齐 daily_mood 的轻打卡）：
- 每日一条"今天在听什么"：歌名（自由文本）+ 听感快选（Russell 环状模型
  上的 6 个采样点，与 mood/daily_mood 同坐标系）+ 可选一句话；
- 沉淀管线从聊天中提取音乐偏好事实进 user.md（sediment prompt 已挂）；
- 最近听感注入对话上下文（fresh_context，净化后进 prompt），让 ohmo 能
  自然提起"你最近在循环的那首歌"；
- 连续低沉听感 → proactive 问候转柔（与 daily_mood 的 mood_hint 同通道）。

隐私：与 locations 同红线——数据只有用户亲手打卡的记录，DELETE 端点
一键清除，delete_user 联动清库。PG 未配置时端点层 503；查询失败静默降级。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any

from config import now_local, today_local

# 听感快选：emoji → (key, 中文名, valence, energy)，环状模型采样点（音乐语境）
PRESETS: dict[str, dict[str, Any]] = {
    "hype":      {"emoji": "🔥", "label": "燥",     "valence": 0.6,  "energy": 0.9},
    "groovy":    {"emoji": "🕺", "label": "轻快",   "valence": 0.5,  "energy": 0.6},
    "calm":      {"emoji": "🌊", "label": "安静",   "valence": 0.3,  "energy": 0.2},
    "healing":   {"emoji": "🫂", "label": "治愈",   "valence": 0.2,  "energy": 0.35},
    "wistful":   {"emoji": "🌧", "label": "伤感",   "valence": -0.5, "energy": 0.25},
    "venting":   {"emoji": "⚡", "label": "发泄",   "valence": -0.4, "energy": 0.85},
}
LOW_VALENCE = -0.1        # valence ≤ 此值算"低沉听感"（与 daily_mood 口径一致）
LOW_STREAK_N = 2          # 连续这么多次低沉 → proactive 问候转柔
FRESH_DAYS = 3            # 打卡超过这么多天就不进对话上下文（别拿旧歌硬聊）
MAX_TRACK_LEN = 80
MAX_NOTE_LEN = 60
MAX_LYRICS_LEN = 300      # 歌词分析的单次输入上限（贴一句/一段，不是全文）

# 听歌场景（研究依据：Linnemann 2017 音乐-压力效应高度依赖时段与情境；
# Hennessy 2025 怀旧音乐激活自传体记忆网络——"怀念过去"是记忆入口信号）
SCENES: dict[str, str] = {
    "commute": "通勤路上",
    "focus": "工作/学习",
    "workout": "运动健身",
    "bedtime": "睡前",
    "late_night": "深夜发呆",
    "nostalgia": "怀念过去",
    "random": "随便听听",
}
LATE_NIGHT_START = 22     # 深夜窗口 [22, 次日6)：打卡时段落在此窗口是状态信号
LATE_NIGHT_END = 6

# ---------------- 歌词情感词典（本地 · 零依赖 · 音乐语境精选） ----------------
# 思路沿用中文情感词典传统（BosonNLP/NTUSD 的规则法）：词条 → [-1,1] 效价权重，
# 另配独立能量词表（快/燃/燥 → 高唤醒，静/慢/柔 → 低唤醒；依据 Yang 2025
# 速度-唤醒研究）。词典为歌词语境手工精选（孤独/离别/燃/治愈等主题词），
# 不含第三方词典原文（授权与体积都不适合运行时内置）。
_LEX_VALENCE: dict[str, float] = {
    # 低效价（离别/失落/孤独）
    "孤独": -0.8, "寂寞": -0.8, "孤单": -0.7, "独自": -0.5, "一个人": -0.5,
    "伤心": -0.8, "难过": -0.8, "悲伤": -0.9, "悲痛": -0.9, "哀": -0.7,
    "眼泪": -0.7, "泪水": -0.7, "哭": -0.6, "哭泣": -0.8, "泪": -0.5,
    "离别": -0.8, "告别": -0.7, "分手": -0.8, "失去": -0.8, "错过": -0.7,
    "遗憾": -0.7, "后悔": -0.7, "悔": -0.5, "恨": -0.8, "怨": -0.6,
    "空虚": -0.7, "空荡": -0.7, "迷茫": -0.6, "彷徨": -0.6, "无助": -0.8,
    "绝望": -0.9, "崩溃": -0.8, "心碎": -0.9, "破碎": -0.7, "撕裂": -0.7,
    "消逝": -0.6, "褪色": -0.6, "苍白": -0.5, "冰冷": -0.6, "冷漠": -0.6,
    "沉默": -0.4, "沉重": -0.6, "黑暗": -0.6, "深渊": -0.8, "坠落": -0.7,
    "跌落": -0.6, "困住": -0.7, "束缚": -0.6, "挣扎": -0.7, "煎熬": -0.8,
    "折磨": -0.8, "麻木": -0.6, "冷清": -0.6, "凋谢": -0.6, "枯萎": -0.6,
    "落叶": -0.4, "秋风": -0.4, "寒风": -0.5, "冷雨": -0.5, "阴天": -0.4,
    "苦涩": -0.7, "辛酸": -0.7, "委屈": -0.7, "心酸": -0.7, "叹息": -0.5,
    "无奈": -0.6, "遗忘": -0.5, "忘不掉": -0.7, "放不下": -0.7, "挽回": -0.5,
    "来不及": -0.6, "追不回": -0.7, "回不去": -0.7, "背叛": -0.8, "谎言": -0.7,
    "欺骗": -0.7, "伤害": -0.7, "受伤": -0.7, "伤口": -0.6, "压抑": -0.7,
    "喘不过": -0.7, "逃离": -0.5, "失落": -0.7, "失眠": -0.6, "辗转": -0.5,
    "徘徊": -0.5, "流浪": -0.5, "想你": -0.4, "想念": -0.5, "思念": -0.5,
    "怀念": -0.3, "青春": -0.2, "当年": -0.3, "旧时光": -0.3, "物是人非": -0.7,
    "天各一方": -0.7, "后会无期": -0.8, "各奔东西": -0.6, "杳无音信": -0.7,
    "可惜": -0.6, "远去": -0.5, "消失": -0.5, "人海": -0.3, "后来": -0.3,
    "散场": -0.6, "落幕": -0.5, "遗憾终老": -0.8,
    # 高效价（爱/希望/活力）
    "爱": 0.8, "恋爱": 0.8, "喜欢": 0.7, "心动": 0.7, "怦然": 0.7,
    "温柔": 0.6, "温暖": 0.7, "拥抱": 0.7, "牵手": 0.7, "陪伴": 0.6,
    "相守": 0.7, "相遇": 0.5, "重逢": 0.7, "微笑": 0.7, "笑": 0.5,
    "快乐": 0.8, "开心": 0.8, "幸福": 0.8, "甜蜜": 0.8, "甜": 0.5,
    "治愈": 0.6, "希望": 0.7, "光": 0.5, "光芒": 0.7, "阳光": 0.7,
    "晴天": 0.6, "星空": 0.4, "星辰": 0.4, "月光": 0.2, "晚风": 0.3,
    "微风": 0.3, "春天": 0.6, "花开": 0.6, "花香": 0.5, "盛开": 0.6,
    "绽放": 0.6, "梦想": 0.7, "勇气": 0.7, "勇敢": 0.7, "坚强": 0.6,
    "力量": 0.6, "未来": 0.5, "明天": 0.4, "拥有": 0.5, "满足": 0.6,
    "感动": 0.6, "喜悦": 0.7, "心跳": 0.4, "安宁": 0.5, "平静": 0.4,
    "宁静": 0.5, "安好": 0.5, "岁月静好": 0.7, "细水长流": 0.5,
    "热血": 0.6, "燃烧": 0.5,  # 燃系词同时是正向效价（音乐人常识：燃=积极高唤醒）
}
_LEX_ENERGY: dict[str, float] = {
    # 高唤醒（快节奏/燃系词汇，Yang 2025：快速→愤怒/快乐等高唤醒情绪）
    "燃烧": 0.9, "热血": 0.9, "沸腾": 0.9, "呐喊": 0.9, "咆哮": 0.9,
    "狂欢": 0.9, "摇滚": 0.8, "燥": 0.9, "电": 0.7, "音浪": 0.8,
    "奔跑": 0.8, "飞翔": 0.7, "翱翔": 0.7, "自由": 0.6, "追逐": 0.7,
    "冲": 0.8, "冲刺": 0.9, "冲破": 0.8, "突破": 0.8, "超越": 0.8,
    "巅峰": 0.8, "荣光": 0.7, "疯狂": 0.8, "跳跃": 0.7, "跳舞": 0.8,
    "舞动": 0.8, "律动": 0.7, "节奏": 0.6, "烈日": 0.5, "风暴": 0.7,
    # 低唤醒（安静/舒缓解压词汇）
    "安静": 0.15, "静静": 0.15, "轻": 0.2, "轻柔": 0.2, "柔": 0.2,
    "慢": 0.2, "慢慢": 0.2, "淡": 0.25, "睡": 0.15, "入睡": 0.1,
    "沉": 0.2, "沉静": 0.15, "夜色": 0.2, "晚安": 0.15, "梦乡": 0.15,
    "摇篮": 0.15, "细雨": 0.25, "云": 0.25, "海浪": 0.3, "风铃": 0.2,
}
_NEGATIONS = ("不", "没", "别", "无", "非", "未")

_CTX_TTL_SECONDS = 600.0  # 对话注入行的进程内缓存（低频数据，别每条消息都查库）
_ctx_cache: dict[str, tuple[float, str]] = {}
_ctx_lock = threading.Lock()


def _pool():
    import conversations as cv

    return cv.pool()


def _ensure_table(conn: Any) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS music_logs (
               user_id TEXT NOT NULL,
               day DATE NOT NULL,
               local_hour SMALLINT NOT NULL CHECK (local_hour BETWEEN 0 AND 23),
               track TEXT NOT NULL,
               preset TEXT NOT NULL,
               valence REAL NOT NULL,
               energy REAL NOT NULL,
               note TEXT NOT NULL DEFAULT '',
               scene TEXT NOT NULL DEFAULT '',
               created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
               PRIMARY KEY (user_id, day)
           )"""
    )
    # 早期建过的表补场景列（与 sediment_state.summary_msg_id 同款自愈）
    conn.execute("ALTER TABLE music_logs ADD COLUMN IF NOT EXISTS scene TEXT NOT NULL DEFAULT ''")


def preset_of(key: str) -> dict[str, Any] | None:
    return PRESETS.get((key or "").strip())


def scene_of(key: str) -> str:
    """场景 key → 中文标签；未知/空返回空串（场景是可选维度）。"""
    return SCENES.get((key or "").strip(), "")


def analyze_lyrics(text: str) -> dict[str, Any]:
    """贴一句/一段歌词 → 本地词典效价·能量估计 + 推荐听感（纯函数，零依赖）。

    专业音乐人视角的落地：拿不到音频时，歌词是歌曲情绪最直接的文本证据。
    规则法（中文情感词典传统）：命中词计权平均 → valence；能量词独立计分；
    二元否定（不/没/别…）翻转紧随其后的命中词。无命中返回 suggested=None，
    绝不瞎猜。
    """
    text = (text or "").strip()[:MAX_LYRICS_LEN]
    if not text:
        return {"valence": 0.0, "energy": 0.5, "suggested": None, "hits": []}

    val_hits: list[tuple[str, float]] = []
    for word, w in _LEX_VALENCE.items():
        idx = text.find(word)
        while idx != -1:
            eff = w
            prefix = text[max(0, idx - 2):idx]
            if any(prefix.endswith(n) for n in _NEGATIONS):
                eff = -w * 0.6  # 否定翻转（"不难过"偏正但弱于直接说"开心"）
            val_hits.append((word, eff))
            idx = text.find(word, idx + len(word))
    ene_hits: list[tuple[str, float]] = []
    for word, w in _LEX_ENERGY.items():
        if word in text:
            ene_hits.append((word, w))

    valence = sum(w for _, w in val_hits) / len(val_hits) if val_hits else 0.0
    if ene_hits:
        energy = min(1.0, sum(w for _, w in ene_hits) / len(ene_hits) + 0.3)
    else:
        energy = 0.5  # 无能量线索给中性
    suggested = _nearest_preset(valence, energy) if val_hits else None
    return {
        "valence": round(max(-1.0, min(1.0, valence)), 3),
        "energy": round(energy, 3),
        "suggested": suggested,
        "hits": [w for w, _ in val_hits[:8]],
    }


def _nearest_preset(valence: float, energy: float) -> str:
    """效价×能量平面上离最近的听感（与用户共享同一坐标系，推荐才有共识）。"""
    best, best_d = None, None
    for key, p in PRESETS.items():
        d = (p["valence"] - valence) ** 2 + (p["energy"] - energy) ** 2
        if best_d is None or d < best_d:
            best, best_d = key, d
    return best or "calm"


def _suspicious(text: str) -> bool:
    """复用注入防线：track/note 是用户输入且会进 ohmo 的 prompt——
    与 memory_add / onboarding / sediment 同一道判定，防线不分入口。"""
    try:
        from conversations import _suspicious_fact
    except Exception:
        return True  # 判定不可用时宁可保守拒绝
    return _suspicious_fact(text)


def check_in(user_id: str, track: str, preset: str, note: str = "", *,
             scene: str = "", now: datetime | None = None) -> dict[str, Any] | None:
    """记录/覆盖今天的听歌打卡（一天一条，重报即改口），返回当天记录。

    scene：可选听歌场景（SCENES 的 key，未知一律按未选处理）。
    track/note 含注入措辞时返回 None（调用方 400）——打卡数据会被注入
    对话 prompt，不能成为投毒入口。
    """
    p = preset_of(preset)
    track = (track or "").strip()[:MAX_TRACK_LEN]
    note = (note or "").strip()[:MAX_NOTE_LEN]
    scene = scene if scene in SCENES else ""
    if not p or not track or not user_id:
        return None
    if _suspicious(track) or (note and _suspicious(note)):
        return None
    now = now or now_local()  # 业务时区：day/hour 都按用户本地口径
    with _pool().connection() as conn:
        _ensure_table(conn)
        conn.execute(
            """INSERT INTO music_logs
                   (user_id, day, local_hour, track, preset, valence, energy, note, scene)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_id, day) DO UPDATE SET
                   local_hour = EXCLUDED.local_hour, track = EXCLUDED.track,
                   preset = EXCLUDED.preset, valence = EXCLUDED.valence,
                   energy = EXCLUDED.energy, note = EXCLUDED.note,
                   scene = EXCLUDED.scene, updated_at = now()""",
            (user_id, now.date(), now.hour, track, preset,
             p["valence"], p["energy"], note, scene),
        )
    _invalidate_cache(user_id)
    return {"day": now.date().isoformat(), "track": track, "preset": preset,
            "feel": p["label"], "valence": p["valence"], "energy": p["energy"],
            "note": note, "scene": scene, "sceneLabel": scene_of(scene)}


def _row_to_dict(r: Any) -> dict[str, Any]:
    preset = str(r["preset"] or "")
    scene = str(r.get("scene") or "") if hasattr(r, "get") else ""
    return {
        "day": r["day"].isoformat() if hasattr(r["day"], "isoformat") else str(r["day"]),
        "hour": int(r["local_hour"]),
        "track": str(r["track"] or ""),
        "preset": preset,
        "feel": PRESETS.get(preset, {}).get("label") or preset,
        "valence": round(float(r["valence"]), 3),
        "energy": round(float(r["energy"]), 3),
        "note": str(r["note"] or ""),
        "scene": scene,
        "sceneLabel": scene_of(scene),
    }


def recent(user_id: str, days: int = 14) -> list[dict[str, Any]]:
    """最近 N 个"有打卡的日子"（旧→新）。PG 不可用返回空表。"""
    days = max(1, min(days, 90))
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            rows = conn.execute(
                """SELECT day, local_hour, track, preset, valence, energy, note, scene
                     FROM (
                       SELECT * FROM music_logs WHERE user_id = %s
                        ORDER BY day DESC LIMIT %s
                   ) t ORDER BY day ASC""",
                (user_id, days),
            ).fetchall()
    except Exception:
        return []
    return [_row_to_dict(r) for r in rows]


def today_entry(user_id: str) -> dict[str, Any] | None:
    """今天是否已打卡（前端"已打卡"态）。"""
    try:
        with _pool().connection() as conn:
            _ensure_table(conn)
            row = conn.execute(
                """SELECT day, local_hour, track, preset, valence, energy, note, scene
                     FROM music_logs WHERE user_id = %s AND day = %s""",
                (user_id, today_local()),
            ).fetchone()
    except Exception:
        return None
    return _row_to_dict(row) if row else None


def purge(user_id: str) -> int:
    """一键清除该用户全部听歌打卡（隐私红线），返回删除行数。"""
    with _pool().connection() as conn:
        _ensure_table(conn)  # 全新库上从未打过卡也会走到这里，缺表不是错
        row = conn.execute("DELETE FROM music_logs WHERE user_id = %s", (user_id,))
    _invalidate_cache(user_id)
    return getattr(row, "rowcount", 0) or 0


# ---------------- 状态信号（纯函数，供单测与 proactive） ----------------

def is_late_hour(hour: int) -> bool:
    """深夜窗口 [22, 次日6)：研究里深夜听歌与反刍情绪强相关。"""
    return hour >= LATE_NIGHT_START or hour < LATE_NIGHT_END


def is_low_streak(rows: list[dict[str, Any]], *, n: int = LOW_STREAK_N) -> bool:
    """最近 n 次**有打卡**的听感是否全为低沉（伤感/发泄）。

    只看有记录的日子（漏打卡不打断判断）；打卡频次低，n 默认 2。
    """
    vals = [float(r["valence"]) for r in rows if isinstance(r, dict) and "valence" in r]
    if len(vals) < n:
        return False
    return all(v <= LOW_VALENCE for v in vals[-n:])


def low_streak(user_id: str, *, n: int = LOW_STREAK_N) -> bool:
    """proactive 问候转柔的判断口。任何失败返回 False（无感知照常问候）。"""
    try:
        rows = recent(user_id, n)
    except Exception:
        return False
    return is_low_streak(rows, n=n)


# ---------------- 听歌画像（纵向基线与偏离） ----------------

def build_profile(rows: list[dict[str, Any]], *, recent_n: int = 7) -> dict[str, Any]:
    """从打卡序列聚合唱歌画像（纯函数）。研究依据：听歌行为有稳定的个人
    映夜节律（Spotify Research 2019），**相对自身基线的偏离**才是状态信号。

    recent_avg - overall_avg < 0 说明最近听感在往下走（比"平均值低"更有意义）。
    """
    if not rows:
        return {"count": 0, "lowRatio": 0.0, "lateNightRatio": 0.0,
                "sceneDist": {}, "recentValenceAvg": None, "drift": None}
    n = len(rows)
    low = sum(1 for r in rows if float(r.get("valence", 0)) <= LOW_VALENCE)
    late = sum(1 for r in rows if is_late_hour(int(r.get("hour", 12))))
    scene_dist: dict[str, int] = {}
    for r in rows:
        label = r.get("sceneLabel") or r.get("scene") or ""
        if label:
            scene_dist[str(label)] = scene_dist.get(str(label), 0) + 1
    overall = sum(float(r.get("valence", 0)) for r in rows) / n
    recent_rows = rows[-recent_n:] if n >= 3 else rows
    recent_avg = sum(float(r.get("valence", 0)) for r in recent_rows) / len(recent_rows)
    return {
        "count": n,
        "lowRatio": round(low / n, 3),
        "lateNightRatio": round(late / n, 3),
        "sceneDist": scene_dist,
        "recentValenceAvg": round(recent_avg, 3),
        "drift": round(recent_avg - overall, 3),  # 负值 = 近期听感低于个人基线
    }


def profile(user_id: str, days: int = 30) -> dict[str, Any]:
    """近 N 天听歌画像（PG 不可用返回空画像）。"""
    try:
        rows = recent(user_id, days)
    except Exception:
        rows = []
    return build_profile(rows)


def profile_line(p: dict[str, Any]) -> str:
    """画像 → 给 ohmo 的一句中性观察（不下诊断，只给事实组合）。"""
    if not p or p.get("count", 0) < 3:
        return ""
    bits: list[str] = []
    if p.get("lateNightRatio", 0) >= 0.4:
        bits.append(f"打卡里 {int(p['lateNightRatio'] * 100)}% 发生在深夜（22 点后）")
    if p.get("lowRatio", 0) >= 0.5:
        bits.append("过半是伤感/发泄向的歌")
    if p.get("drift") is not None and p["drift"] <= -0.2:
        bits.append("最近听感比他自己的基线更低")
    top_scene = max(p.get("sceneDist") or {}, key=lambda k: p["sceneDist"][k], default=None)
    if top_scene:
        bits.append(f"最常见场景是「{top_scene}」")
    if not bits:
        return ""
    return "；".join(bits)


def _invalidate_cache(user_id: str) -> None:
    with _ctx_lock:
        _ctx_cache.pop(user_id, None)


def fresh_context_line(user_id: str) -> str:
    """给对话上下文的一行听感背景（最近一次打卡在 FRESH_DAYS 天内才返回空串以外的东西）。

    进程内缓存 _CTX_TTL_SECONDS：低频数据不必每条消息查一次库；
    打卡/清除时主动失效。行内容会进 ohmo 的 prompt，track 已在打卡入口
    过净化，这里再做一道防御（判定失败就不注入，宁可少说不说毒）。
    """
    now_ts = time.time()
    with _ctx_lock:
        hit = _ctx_cache.get(user_id)
        if hit is not None:
            ts, line = hit
            if now_ts - ts < _CTX_TTL_SECONDS:
                return line

    line = ""
    try:
        rows = recent(user_id, FRESH_DAYS)
        if rows:
            latest = rows[-1]
            track = (latest.get("track") or "").strip()
            feel = latest.get("feel") or latest.get("preset") or ""
            scene = latest.get("sceneLabel") or ""
            # 打卡太旧就不注入：别拿几周前的歌硬聊
            age_days = _days_since(latest.get("day"))
            fresh = age_days is not None and age_days <= FRESH_DAYS
            if track and feel and fresh and not _suspicious(track):
                where = f"{scene}听" if scene else "听"
                if scene == "深夜发呆" or is_late_hour(int(latest.get("hour", 12))):
                    where = "深夜在听"
                base = f"用户最近{where}《{track}》（听感：{feel}）"
                if scene == "怀念过去":
                    guide = ("怀旧歌单常连着自传体记忆——若话题自然，可以问问他这首歌"
                             "连着哪段回忆、哪个人；不相关就忽略，别硬聊。")
                else:
                    guide = ("若与当前话题自然相关可以轻轻提起，比如问问这首歌对他"
                             "意味着什么；不相关就忽略，别硬聊。")
                line = f"（背景参考：{base}。{guide}）"
    except Exception:
        line = ""
    with _ctx_lock:
        _ctx_cache[user_id] = (now_ts, line)
    return line


def _days_since(day_iso: str | None) -> float | None:
    if not day_iso:
        return None
    try:
        from datetime import date

        d = date.fromisoformat(str(day_iso))
        return (today_local() - d).days
    except ValueError:
        return None


def inject(prompt: str, line: str) -> str:
    """把听感背景作为前缀注入（与 mood.inject 同构；无内容时原样返回）。"""
    if not line:
        return prompt
    return f"{line}\n\n{prompt}"
