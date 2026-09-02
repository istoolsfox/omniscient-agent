"""通用游戏事件存储：白名单校验 + JSONL 落盘 + 读取最近终局记录。

游戏中心（2048 / 贪吃蛇 / 五子棋等）与石头剪刀布共用"节点全量落盘"约定：
每局 start/move/end/insight 都追加到用户沙箱 games/<game>.jsonl，
供后续"通过游戏了解用户观念"的数据分析。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

GAMES_DIR = "games"

# 允许落盘的游戏标识与事件类型（白名单，防路径穿越与垃圾数据）
# rich=大富翁经营模拟，love=恋爱模拟（模块二：理性棋类之外补齐感性与长线经营）
ALLOWED_GAMES = frozenset({"rps", "g2048", "snake", "gomoku", "rich", "love"})
ALLOWED_TYPES = frozenset({"start", "move", "end", "event", "insight"})
MAX_DATA_BYTES = 8 * 1024  # 单条 data 上限
# 服务端保留字段：客户端 data 携带会伪造事件类型/时间戳（如 data.type="end" 刷成就）
RESERVED_KEYS = frozenset({"ts", "type"})


def validate(game: str, type_: str, data: dict | None) -> tuple[str, str, dict]:
    """校验游戏标识/事件类型/数据体；非法输入抛 ValueError。"""
    if game not in ALLOWED_GAMES:
        raise ValueError(f"未知游戏: {game!r}")
    if type_ not in ALLOWED_TYPES:
        raise ValueError(f"未知事件类型: {type_!r}")
    data = data or {}
    if not isinstance(data, dict):
        raise ValueError("data 必须是对象")
    clash = RESERVED_KEYS & data.keys()
    if clash:
        raise ValueError(f"data 不能包含服务端保留字段: {sorted(clash)}")
    if len(json.dumps(data, ensure_ascii=False).encode()) > MAX_DATA_BYTES:
        raise ValueError("data 超过大小限制")
    return game, type_, data


def append_event(user_home: Path, game: str, type_: str, data: dict | None = None) -> dict:
    """追加一条游戏事件到 games/<game>.jsonl，返回落盘记录（含 ts）。

    ts/type 由服务端生成并置于展开 data 之后——即使校验被绕过，
    客户端也无法覆盖这两个身份字段。
    """
    game, type_, data = validate(game, type_, data)
    record = {
        **data,
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "type": type_,
    }
    path = user_home / GAMES_DIR / f"{game}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def last_end_record(user_home: Path, game: str) -> dict | None:
    """读取某游戏最近一条 end 记录（供终局洞察）；无则返回 None。"""
    if game not in ALLOWED_GAMES:
        return None
    path = user_home / GAMES_DIR / f"{game}.jsonl"
    if not path.exists():
        return None
    last = None
    try:
        with path.open(encoding="utf-8") as fh:
            for raw in fh:
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if row.get("type") == "end":
                    last = row
    except OSError:
        return None
    return last
