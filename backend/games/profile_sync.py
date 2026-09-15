"""游戏画像反哺对话——"游戏即画像输入"的最后一公里。

ohmo 每轮对话都会读沙箱 .ohmo/user.md（proactive.read_persona 同理），
本模块把 games/analysis.analyze_user 的结果（画像标签/各游戏高光/当前目标）
以固定标记段落写入 user.md，聊天与主动关怀即可自然引用游戏行为
（"你猜拳连出三次石头""五子棋还没开张"）。

设计：
- 幂等：固定标记 <!-- game-profile:start --> ... end 之间的内容整体替换，
  绝不追加堆积；
- 原子：临时文件 + os.replace，并发读不半写；
- 安静：一局都玩过才写段落；没有游戏数据时移除段落，user.md 不留空标题；
- 纯标准库 + games.analysis，毫秒级，可在请求线程同步调用。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from games.analysis import GAME_LABELS, analyze_user

START = "<!-- game-profile:start -->"
END = "<!-- game-profile:end -->"
_SECTION_RE = re.compile(re.escape(START) + r"[\s\S]*?" + re.escape(END))

# 段落体量上限：user.md 会进 ohmo 的 system 上下文，必须克制
_MAX_TAGS = 6
_MAX_GOALS = 4


def _per_game_highlights(per_game: dict[str, Any]) -> list[str]:
    """每款游戏挑一条最能代表水平的数字。"""
    out: list[str] = []
    g = per_game.get("g2048", {})
    if g.get("plays"):
        out.append(f"2048 最高 {g.get('best_score', 0)} 分/最大 {g.get('max_tile', 0)}")
    s = per_game.get("snake", {})
    if s.get("plays"):
        out.append(f"贪吃蛇最长 {s.get('len_max', 0)} 节")
    w = per_game.get("gomoku", {})
    if w.get("plays"):
        out.append(f"五子棋 {w.get('wins', 0)} 胜 {w.get('losses', 0)} 负")
    r = per_game.get("rps", {})
    if r.get("plays"):
        rate = r.get("win_rate")
        out.append("猜拳胜率 {}%".format(int(rate * 100)) if rate is not None else "猜拳开过局")
    rc = per_game.get("rich", {})
    if rc.get("plays"):
        out.append(f"大富翁最高净资产 {rc.get('best_net', 0)}")
    lv = per_game.get("love", {})
    if lv.get("plays"):
        ending = "告白成功" if lv.get("confessed") else "还没告白成功"
        out.append(f"恋爱模拟{ending}（心动最高 {lv.get('best_affection', 0)}）")
    return out


def build_section(data: dict[str, Any]) -> str | None:
    """把分析结果压成 user.md 段落（含首尾标记，供整体替换）；无游戏数据返回 None。"""
    if not data.get("total_plays"):
        return None
    lines = [START, "## 游戏画像（ohmo 自动观察，可放心引用，勿手改）"]

    tags = [t for t in (data.get("profile") or []) if t.get("tag")]
    tags = list(reversed(tags))[:_MAX_TAGS]  # 后追加的标签更综合，优先保留
    if tags:
        lines.append("行为标签：" + "；".join(f"{t['tag']}（{t['evidence']}）" for t in tags))

    highlights = _per_game_highlights(data.get("per_game", {}))
    if highlights:
        lines.append("战绩速览：" + "；".join(highlights))

    goals = [g for g in (data.get("goals") or []) if not str(g.get("goal", "")).startswith("还没玩过")][:_MAX_GOALS]
    if goals:
        lines.append("最近目标：" + "；".join(
            f"{GAME_LABELS.get(g['game'], g['game'])}·{g['goal']}" for g in goals))
    lines.append(END)
    return "\n".join(lines)


def sync_game_profile(user_home: Path) -> bool:
    """分析该用户全部游戏数据并更新 user.md 标记段落。返回是否有变更。

    持沙箱锁：与 onboarding 写 user.md、ohmo 运行时读 user.md 互斥
    （read-modify-write 不加锁会被并发更新覆盖丢段落）。
    """
    try:
        from users import lock_home

        data = analyze_user(user_home)
        section = build_section(data)
        md_path = user_home / ".ohmo" / "user.md"

        with lock_home(user_home):
            try:
                base = md_path.read_text(encoding="utf-8")
            except OSError:
                base = ""

            if section is None:
                new = _SECTION_RE.sub("", base).rstrip("\n")
                new = new + "\n" if new else new
            elif _SECTION_RE.search(base):
                new = _SECTION_RE.sub(section, base)
            else:
                base_stripped = base.rstrip("\n")
                new = (base_stripped + "\n\n" if base_stripped else "") + section + "\n"

            if new == base:
                return False
            md_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = md_path.with_name(".user.md.tmp")
            tmp.write_text(new, encoding="utf-8")
            os.replace(tmp, md_path)
            return True
    except Exception:
        return False  # 画像是增益，失败静默
