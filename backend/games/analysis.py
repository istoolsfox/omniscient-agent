"""游戏行为分析引擎——"通过用户所做的事，分析用户这个人"。

读取用户沙箱里全部游戏事件（games/*.jsonl），产出四层结果：

1. per_game   每款游戏的统计（局数/最高分/胜率/死因分布/出拳分布/思考时长…）
2. profile    跨游戏画像标签（风险偏好/决策速度/耐心/竞争性/好奇心，每条带数据依据）
3. achievements  成就墙（规则化徽章，已解锁/未解锁）
4. goals      推断出的当前目标（冲下一块方块/赢 ohmo 一局/胜率过五成…）
5. timeline   最近对局轨迹（时间 + 游戏 + 结果摘要）

纯标准库、只读分析，不改任何数据。
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from games.store import ALLOWED_GAMES, GAMES_DIR

GAME_LABELS = {"g2048": "2048", "snake": "贪吃蛇", "gomoku": "五子棋", "rps": "猜拳"}
DIR_CN = {"up": "上", "down": "下", "left": "左", "right": "右"}

SESSION_GAP_MINUTES = 60  # 相邻终局间隔超过该值视为新会话


# ---------- 读取 ----------

def _read_events(user_home: Path, game: str) -> list[dict]:
    path = user_home / GAMES_DIR / f"{game}.jsonl"
    if not path.exists():
        return []
    rows: list[dict] = []
    try:
        with path.open(encoding="utf-8") as fh:
            for raw in fh:
                try:
                    rows.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return rows


def _max_lose_streak(ends: list[dict]) -> int:
    """按时间序统计用户最长连败（借鉴对战类数据集的 tilt/连败检测口径；
    平局不打断也不累计）。"""
    streak = best = 0
    for e in sorted(ends, key=lambda x: str(x.get("ts", ""))):
        winner = e.get("winner")
        if winner == "ai":
            streak += 1
            best = max(best, streak)
        elif winner == "user":
            streak = 0
    return best


def _session_stats(all_ends: list[dict]) -> dict:
    """跨游戏会话节奏：最长单次连打局数 + 最猛的一天。

    借鉴 Netflix/MovieLens 类行为数据的会话切分做法：相邻事件间隔
    超过阈值即切开。
    """
    ends = [e for e in all_ends if e.get("ts")]
    if not ends:
        return {}
    ends.sort(key=lambda x: str(x.get("ts", "")))
    max_session = current = 1
    prev_ts = None
    for e in ends:
        try:
            ts = datetime.fromisoformat(str(e["ts"]))
        except ValueError:
            continue
        if prev_ts is not None:
            gap = (ts - prev_ts).total_seconds() / 60
            current = current + 1 if 0 <= gap <= SESSION_GAP_MINUTES else 1
            max_session = max(max_session, current)
        prev_ts = ts
    by_day: Counter = Counter(str(e["ts"])[:10] for e in ends)
    busiest_day, busiest_count = by_day.most_common(1)[0]
    return {
        "max_session_plays": max_session,
        "busiest_day": busiest_day,
        "busiest_day_plays": busiest_count,
    }


# ---------- 每款游戏 ----------

def _analyze_g2048(rows: list[dict]) -> dict:
    ends = [r for r in rows if r.get("type") == "end"]
    moves = [r for r in rows if r.get("type") == "move"]
    dirs = Counter(DIR_CN.get(m.get("dir"), m.get("dir")) for m in moves)
    reach = [r.get("reach") for r in rows if r.get("type") == "event" and r.get("reach")]
    total_moves = sum(int(e.get("moves", 0) or 0) for e in ends)
    best = max((int(e.get("score", 0) or 0) for e in ends), default=0)
    max_tile = max((int(e.get("max_tile", 0) or 0) for e in ends), default=0)
    avg_score = round(sum(int(e.get("score", 0) or 0) for e in ends) / len(ends), 1) if ends else 0
    return {
        "plays": len(ends),
        "best_score": best,
        "avg_score": avg_score,
        "max_tile": max_tile,
        "total_moves": total_moves,
        "dir_habit": dict(dirs.most_common()),
        "reach_2048": 2048 in reach,
    }


def _analyze_snake(rows: list[dict]) -> dict:
    ends = [r for r in rows if r.get("type") == "end"]
    deaths = Counter(str(e.get("death")) for e in ends)
    best = max((int(e.get("score", 0) or 0) for e in ends), default=0)
    len_max = max((int(e.get("len_max", 0) or 0) for e in ends), default=0)
    total_time = sum(int(e.get("duration_s", 0) or 0) for e in ends)
    return {
        "plays": len(ends),
        "best_score": best,
        "len_max": len_max,
        "deaths": dict(deaths),
        "total_seconds": total_time,
    }


def _analyze_gomoku(rows: list[dict]) -> dict:
    ends = [r for r in rows if r.get("type") == "end"]
    user_moves = [r for r in rows if r.get("type") == "move" and r.get("side") == "user"]
    thinks = [int(r.get("think_ms", 0) or 0) for r in user_moves if r.get("think_ms") is not None]
    undos = sum(1 for r in rows if r.get("type") == "event" and r.get("undo"))
    wins = sum(1 for e in ends if e.get("winner") == "user")
    avg_think = round(sum(thinks) / len(thinks) / 1000, 1) if thinks else None
    return {
        "plays": len(ends),
        "wins": wins,
        "losses": sum(1 for e in ends if e.get("winner") == "ai"),
        "draws": sum(1 for e in ends if e.get("winner") == "draw"),
        "win_rate": round(wins / len(ends), 2) if ends else None,
        "think_s_avg": avg_think,
        "think_samples": len(thinks),
        "undo_count": undos,
        "total_moves": len(user_moves),
        "max_lose_streak": _max_lose_streak(ends),
    }


def _analyze_rps(rows: list[dict]) -> dict:
    ends = [r for r in rows if r.get("type") == "end"]
    punches: list[str] = []
    for e in ends:
        punches.extend(e.get("user_move_seq") or [])
    dist = Counter(punches)
    wins = sum(1 for e in ends if e.get("winner") == "user")
    strategies = Counter(
        s for e in ends for s in (e.get("strategies") or [])
    )
    # 最长连出（同一拳连续次数）
    streak, best_streak = 1, 0 if not punches else 1
    for a, b in zip(punches, punches[1:]):
        streak = streak + 1 if a == b else 1
        best_streak = max(best_streak, streak)
    cn = {"rock": "石头", "scissors": "剪刀", "paper": "布"}
    return {
        "plays": len(ends),
        "wins": wins,
        "win_rate": round(wins / len(ends), 2) if ends else None,
        "punch_dist": {cn.get(k, k): v for k, v in dist.most_common()},
        "best_streak": best_streak,
        "ai_markov_seen": strategies.get("markov", 0),
        "max_lose_streak": _max_lose_streak(ends),
    }


_ANALYZERS = {
    "g2048": _analyze_g2048,
    "snake": _analyze_snake,
    "gomoku": _analyze_gomoku,
    "rps": _analyze_rps,
}


# ---------- 画像标签（每条带数据依据） ----------

def _build_profile(per_game: dict, sessions: dict | None = None) -> list[dict]:
    tags: list[dict] = []

    g, s, w, r = per_game.get("g2048", {}), per_game.get("snake", {}), \
        per_game.get("gomoku", {}), per_game.get("rps", {})

    # 风险偏好：贪吃蛇死法 + 长度
    if s.get("plays"):
        wall = s["deaths"].get("wall", 0)
        self_hit = s["deaths"].get("self", 0)
        if s["len_max"] >= 12:
            tags.append({"tag": "能苟会玩", "evidence": f"贪吃蛇最长冲到 {s['len_max']} 节"})
        elif s["plays"] >= 2 and wall >= self_hit and s["best_score"] <= 5:
            tags.append({"tag": "莽劲十足", "evidence": f"{s['plays']} 局里 {wall} 局撞墙，最高才 {s['best_score']} 分，冲得猛"})
    # 冒险合并：2048 高分/大方块
    if g.get("max_tile", 0) >= 512:
        tags.append({"tag": "敢想敢拼", "evidence": f"2048 合出过 {g['max_tile']} 的大方块"})
    elif g.get("plays") and g["max_tile"] <= 64:
        tags.append({"tag": "稳健保守", "evidence": f"2048 打了 {g['plays']} 局，最大方块停在 {g['max_tile']}"})

    # 决策速度：五子棋思考时长
    if w.get("think_s_avg") is not None and w.get("think_samples", 0) >= 3:
        if w["think_s_avg"] <= 2.0:
            tags.append({"tag": "直觉型选手", "evidence": f"五子棋平均每步 {w['think_s_avg']}s 就落子"})
        elif w["think_s_avg"] >= 5.0:
            tags.append({"tag": "深思熟虑", "evidence": f"五子棋平均每步想 {w['think_s_avg']}s"})

    # 竞争性：连败仍战 / 胜率
    if w.get("plays", 0) >= 2 and w.get("wins", 0) == 0:
        tags.append({"tag": "不服输", "evidence": f"五子棋连败 {w['losses']} 局还在开新局"})
    if r.get("plays", 0) >= 2 and (r.get("win_rate") or 0) >= 0.6:
        tags.append({"tag": "赢面在手", "evidence": f"猜拳胜率 {int(r['win_rate'] * 100)}%"})

    # 连败韧性：最长连败仍继续开局（tilt 检测口径，借鉴对战类行为数据集）
    worst_streak = max(w.get("max_lose_streak", 0), r.get("max_lose_streak", 0))
    if worst_streak >= 4:
        game_cn = "五子棋" if w.get("max_lose_streak", 0) >= r.get("max_lose_streak", 0) else "猜拳"
        tags.append({"tag": "越挫越勇",
                     "evidence": f"{game_cn}最长连败 {worst_streak} 局仍接着打"})
    elif worst_streak >= 2 and (w.get("plays", 0) + r.get("plays", 0)) >= 4:
        tags.append({"tag": "拿得起放得下",
                     "evidence": "连败两三局就换游戏或收手，不跟自己较劲"})

    # 套路坚定：猜拳连出
    if r.get("best_streak", 0) >= 3:
        tags.append({"tag": "套路坚定", "evidence": f"猜拳连出同一拳 {r['best_streak']} 次"})

    # 好奇心：玩过的游戏数
    played = sum(1 for v in per_game.values() if v.get("plays"))
    if played == len(per_game):
        tags.append({"tag": "全都想试试", "evidence": f"四款游戏都玩过（共 {sum(v['plays'] for v in per_game.values())} 局）"})
    elif played >= 2:
        tags.append({"tag": "好奇心旺", "evidence": f"已体验 {played} 款游戏"})

    # 会话节奏：单次连打爆发（会话切分借鉴推荐系统行为数据的做法）
    if sessions and sessions.get("max_session_plays", 0) >= 8:
        tags.append({"tag": "沉浸式玩家",
                     "evidence": f"最长一次连打 {sessions['max_session_plays']} 局"
                     f"（{sessions.get('busiest_day', '')}）"})
    return tags


# ---------- 成就墙 ----------

_ACHIEVEMENT_DEFS: list[dict] = [
    {"id": "first_play", "name": "初来乍到", "desc": "完成第一局游戏"},
    {"id": "all_games", "name": "全能玩家", "desc": "四款游戏都玩过"},
    {"id": "tile_256", "name": "方块新秀", "desc": "2048 合出 256"},
    {"id": "tile_1024", "name": "方块大师", "desc": "2048 合出 1024"},
    {"id": "score_1000", "name": "千分俱乐部", "desc": "2048 单局破 1000 分"},
    {"id": "snake_12", "name": "蛇皮走位", "desc": "贪吃蛇长度达到 12"},
    {"id": "gomoku_win", "name": "执黑首胜", "desc": "赢下 ohmo 一局五子棋"},
    {"id": "gomoku_100", "name": "百步棋手", "desc": "五子棋累计落子 100 步"},
    {"id": "fast_think", "name": "闪电手", "desc": "五子棋平均 1.5s 内落子（≥5 步）"},
    {"id": "streak_3", "name": "套路王", "desc": "猜拳连出同一拳 3 次"},
]


def _compute_achievements(per_game: dict) -> list[dict]:
    g, s, w, r = per_game.get("g2048", {}), per_game.get("snake", {}), \
        per_game.get("gomoku", {}), per_game.get("rps", {})
    played_any = any(v.get("plays") for v in per_game.values())
    played_all = all(v.get("plays") for v in per_game.values())
    unlocked = {
        "first_play": played_any,
        "all_games": played_all,
        "tile_256": g.get("max_tile", 0) >= 256,
        "tile_1024": g.get("max_tile", 0) >= 1024,
        "score_1000": g.get("best_score", 0) >= 1000,
        "snake_12": s.get("len_max", 0) >= 12,
        "gomoku_win": (w.get("wins", 0)) >= 1,
        "gomoku_100": w.get("total_moves", 0) >= 100,
        "fast_think": w.get("think_s_avg") is not None and w["think_s_avg"] <= 1.5
        and w.get("think_samples", 0) >= 5,
        "streak_3": r.get("best_streak", 0) >= 3,
    }
    return [{**d, "unlocked": bool(unlocked.get(d["id"]))} for d in _ACHIEVEMENT_DEFS]


# ---------- 目标推断 ----------

def _infer_goals(per_game: dict) -> list[dict]:
    goals: list[dict] = []
    g, s, w, r = per_game.get("g2048", {}), per_game.get("snake", {}), \
        per_game.get("gomoku", {}), per_game.get("rps", {})

    if g.get("plays"):
        mt = g["max_tile"]
        nxt = 128 if mt < 128 else 256 if mt < 256 else 512 if mt < 512 else \
            1024 if mt < 1024 else 2048 if mt < 2048 else None
        if nxt:
            goals.append({"game": "g2048", "goal": f"合出 {nxt} 方块（当前纪录 {mt}）"})
    if s.get("plays"):
        lm = s["len_max"]
        if lm < 20:
            goals.append({"game": "snake", "goal": f"贪吃蛇长度冲到 {max(lm + 5, 10)}（当前纪录 {lm}）"})
    if w.get("plays"):
        if w.get("wins", 0) == 0:
            goals.append({"game": "gomoku", "goal": "赢 ohmo 一局五子棋"})
        elif w.get("win_rate", 0) < 0.5:
            goals.append({"game": "gomoku", "goal": "五子棋胜率过五成"})
    if r.get("plays") and (r.get("win_rate") or 0) < 0.5:
        goals.append({"game": "rps", "goal": "猜拳胜率扳回五成"})
    for gid, label in GAME_LABELS.items():
        if not per_game.get(gid, {}).get("plays"):
            goals.append({"game": gid, "goal": f"还没玩过{label}，去试试？"})
    return goals


# ---------- 轨迹时间线 ----------

_SUMMARY_FNS = {
    "g2048": lambda e: f"得分 {e.get('score')} · 最大方块 {e.get('max_tile')}",
    "snake": lambda e: f"{e.get('score')} 个食物 · {e.get('death')} 终",
    "gomoku": lambda e: "你赢了" if e.get("winner") == "user"
        else "ohmo 赢了" if e.get("winner") == "ai" else "平局",
    "rps": lambda e: f"{e.get('user_score')}:{e.get('ai_score')} "
        + ("你赢" if e.get("winner") == "user" else "ohmo 赢" if e.get("winner") == "ai" else "平"),
}


def _timeline(user_home: Path, limit: int = 8) -> list[dict]:
    items: list[dict] = []
    for game in ALLOWED_GAMES:
        for e in _read_events(user_home, game):
            if e.get("type") != "end":
                continue
            items.append({"ts": e.get("ts", ""), "game": game,
                          "label": GAME_LABELS[game], "summary": _SUMMARY_FNS[game](e)})
    items.sort(key=lambda x: x["ts"], reverse=True)
    return items[:limit]


# ---------- 入口 ----------

def analyze_user(user_home: Path) -> dict:
    events = {gid: _read_events(user_home, gid) for gid in ALLOWED_GAMES}
    per_game = {gid: _ANALYZERS[gid](events[gid]) for gid in ALLOWED_GAMES}
    all_ends = [e for rows in events.values() for e in rows if e.get("type") == "end"]
    sessions = _session_stats(all_ends)
    total_plays = sum(v.get("plays", 0) for v in per_game.values())
    return {
        "total_plays": total_plays,
        "per_game": per_game,
        "sessions": sessions,
        "profile": _build_profile(per_game, sessions),
        "achievements": _compute_achievements(per_game),
        "goals": _infer_goals(per_game),
        "timeline": _timeline(user_home),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
