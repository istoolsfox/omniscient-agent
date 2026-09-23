"""石头剪刀布游戏引擎——游戏模块的第一个实现（模块二）。

设计目标（《项目说明.md》具体要求 4）：
- 每一个节点（开局/出拳/终局/洞察）都落盘到用户沙箱 games/rps.jsonl，
  为后续"通过小游戏了解用户观念"的数据分析留全量素材；
- AI 对手不是纯随机：一阶马尔科夫 + 拉普拉斯平滑预测用户下一拳，带探索随机；
  每回合记录所用策略（数据分析素材，也方便日后调难度）；
- 引擎纯逻辑、不依赖 FastAPI，方便单测与复用。

赛制：5 局 3 胜（best_of=5）。
"""

from __future__ import annotations

import json
import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MOVES = ("rock", "scissors", "paper")
BEATS = {"rock": "scissors", "scissors": "paper", "paper": "rock"}
MOVE_CN = {"rock": "石头", "scissors": "剪刀", "paper": "布"}
BEST_OF = 5
WIN_NEEDED = 3

GAMES_DIR = "games"
RPS_LOG = "games/rps.jsonl"

STRATEGY_RANDOM = "random"
STRATEGY_MARKOV = "markov"


def judge(user: str, ai: str) -> str:
    """单局判定：user_win / ai_win / draw。非法输入抛错。"""
    if user not in MOVES or ai not in MOVES:
        raise ValueError(f"非法出拳: {user!r} / {ai!r}")
    if user == ai:
        return "draw"
    return "user_win" if BEATS[user] == ai else "ai_win"


def predict_next(history: list[str]) -> dict[str, float] | None:
    """一阶马尔科夫：由用户最近出拳估计下一拳分布（拉普拉斯平滑）。

    样本不足（<3 个转移）返回 None，调用方退回随机。
    """
    if len(history) < 4:
        return None
    counts: dict[str, dict[str, int]] = {m: {n: 0 for n in MOVES} for m in MOVES}
    for prev, nxt in zip(history, history[1:]):
        counts[prev][nxt] += 1
    last = history[-1]
    row = counts[last]
    total = sum(row.values()) + 3  # 平滑
    return {m: (row[m] + 1) / total for m in MOVES}


def ai_pick(user_history: list[str], rng: random.Random | None = None) -> tuple[str, str]:
    """AI 出拳：能预测就反制（70%），否则随机。返回 (出拳, 策略名)。"""
    rng = rng or random.Random()
    dist = predict_next(user_history)
    if dist and rng.random() < 0.7:
        best = max(dist, key=dist.get)  # 用户最可能出的
        counter = next(m for m in MOVES if BEATS[m] == best)
        return counter, STRATEGY_MARKOV
    return rng.choice(MOVES), STRATEGY_RANDOM


@dataclass
class RpsMatch:
    """一局进行中的比赛（内存态；每步同步落盘，崩溃可弃）。"""

    match_id: str
    user_moves: list[str] = field(default_factory=list)
    ai_moves: list[str] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    strategies: list[str] = field(default_factory=list)
    started_ts: float = field(default_factory=time.time)

    @property
    def user_score(self) -> int:
        return self.results.count("user_win")

    @property
    def ai_score(self) -> int:
        return self.results.count("ai_win")

    @property
    def finished(self) -> bool:
        return self.user_score >= WIN_NEEDED or self.ai_score >= WIN_NEEDED \
            or len(self.results) >= BEST_OF

    @property
    def winner(self) -> str:
        if self.user_score > self.ai_score:
            return "user"
        if self.ai_score > self.user_score:
            return "ai"
        return "draw"

    def round_index(self) -> int:
        return len(self.results) + 1


class RpsGame:
    """按用户隔离的游戏服务：内存保存进行中对局，节点全量落盘。

    同一实例的 start/move 用锁串行化——多线程服务（uvicorn）下并发出拳
    不能穿透赛制判定（曾实测 8 线程打出 8 回合，超过 5 局 3 胜上限）。
    """

    def __init__(self, user_home: Path) -> None:
        self._home = user_home
        self._match: RpsMatch | None = None
        self._lock = threading.Lock()

    # ---------- 落盘 ----------

    def _log(self, record: dict[str, Any]) -> None:
        from config import now_local
        from games.store import rotate_log

        record.setdefault("ts", now_local().isoformat(timespec="seconds"))
        path = self._home / RPS_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        # 与 games/store.append_event 同一轮转策略：rps.jsonl 曾是唯一
        # 只增不轮转的游戏日志（写它没走 store），无上限刷盘
        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                rotate_log(path, max_lines=2000, max_bytes=2 * 1024 * 1024)
        except OSError:
            pass

    # 供外部（如终局洞察）写入节点（与 start/move 同一把实例锁，防并发 append 交错）
    def log_event(self, record: dict[str, Any]) -> None:
        with self._lock:
            self._log(record)

    # ---------- 流程 ----------

    def state(self) -> dict[str, Any]:
        with self._lock:
            return self._state_unlocked()

    def _state_unlocked(self) -> dict[str, Any]:
        if not self._match:
            return {"active": False}
        m = self._match
        return {
            "active": True,
            "match_id": m.match_id,
            "round": m.round_index(),
            "user_score": m.user_score,
            "ai_score": m.ai_score,
            "finished": m.finished,
        }

    def start(self) -> dict[str, Any]:
        with self._lock:
            self._match = RpsMatch(match_id=uuid.uuid4().hex[:12])
            self._log({"type": "start", "match_id": self._match.match_id,
                       "config": {"best_of": BEST_OF, "win_needed": WIN_NEEDED}})
            return self._state_unlocked()

    def move(self, choice: str, rng: random.Random | None = None) -> dict[str, Any]:
        if choice not in MOVES:
            raise ValueError(f"非法出拳: {choice!r}，可选 {'/'.join(MOVES)}")
        with self._lock:
            if not self._match:
                raise RuntimeError("没有进行中的对局，请先 start")
            m = self._match
            if m.finished:
                raise RuntimeError("本局已结束，请重新 start")

            ai_choice, strategy = ai_pick(m.user_moves, rng)
            result = judge(choice, ai_choice)
            m.user_moves.append(choice)
            m.ai_moves.append(ai_choice)
            m.results.append(result)
            m.strategies.append(strategy)

            payload: dict[str, Any] = {
                "type": "move",
                "match_id": m.match_id,
                "round": len(m.results),
                "user": choice,
                "ai": ai_choice,
                "result": result,
                "strategy": strategy,
                "user_move_seq": list(m.user_moves),
                "score": {"user": m.user_score, "ai": m.ai_score},
            }
            self._log(payload)

            if m.finished:
                summary = {
                    "type": "end",
                    "match_id": m.match_id,
                    "winner": m.winner,
                    "user_score": m.user_score,
                    "ai_score": m.ai_score,
                    "rounds": len(m.results),
                    "user_move_seq": list(m.user_moves),
                    "ai_move_seq": list(m.ai_moves),
                    "strategies": list(m.strategies),
                }
                self._log(summary)
                state = {
                    "active": True,
                    "match_id": m.match_id,
                    "round": len(m.results),
                    "user_score": m.user_score,
                    "ai_score": m.ai_score,
                    "finished": True,
                    "winner": m.winner,
                    "user_choice": choice,
                    "ai_choice": ai_choice,
                    "result": result,
                }
                self._match = None  # 终局后清内存态，jsonl 已有全量
                return state

            return {
                "active": True,
                "match_id": m.match_id,
                "round": m.round_index(),
                "user_score": m.user_score,
                "ai_score": m.ai_score,
                "finished": False,
                "user_choice": choice,
                "ai_choice": ai_choice,
                "result": result,
            }

    def last_match_record(self) -> dict[str, Any] | None:
        """从 jsonl 读最近一局的 end 记录（供洞察生成）。

        尾部回扫（tail_lines）：文件已有轮转上限，全文件逐行扫是白付的 IO。
        """
        from users import tail_lines

        path = self._home / RPS_LOG
        if not path.exists():
            return None
        last_end = None
        for raw in tail_lines(path, max_lines=2000, max_bytes=2 * 1024 * 1024):
            try:
                row = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if row.get("type") == "end":
                last_end = row
        return last_end


# ---------- 终局洞察（游戏反哺画像） ----------

INSIGHT_SYSTEM_PROMPT = """你是用户的个人 AI 伙伴 ohmo，刚和用户玩完一局石头剪刀布（5局3胜）。

请根据完整出拳记录，输出 1~2 句轻松的性格观察，像朋友复盘调侃，不要过度解读：
- 可以注意：是否连出同一拳、输后的反应、领先/落后时的风格、第一拳习惯；
- 语气自然带点俏皮，不要列表、不要标题、不要"作为AI"；
- 直接输出这句话本身，30~60 字。"""


def generate_insight(record: dict[str, Any], persona: str, api_key: str,
                     client: Any = None, base_url: str | None = None) -> str | None:
    """终局后生成性格洞察；失败返回 None（静默跳过，不打扰）。"""
    try:
        from config import getenv

        if client is None:
            from openai import OpenAI
            # 洞察在后台线程生成：挂死的上游必须能超时释放线程
            client = OpenAI(
                api_key=api_key,
                base_url=base_url or getenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1"),
                timeout=30, max_retries=1,
            )
        seq = " → ".join(MOVE_CN.get(m, m) for m in record.get("user_move_seq", []))
        user_payload = (
            f"比分：用户 {record.get('user_score')} : {record.get('ai_score')} AI"
            f"（{'用户胜' if record.get('winner') == 'user' else 'AI 胜' if record.get('winner') == 'ai' else '平局'}）\n"
            f"用户出拳序列：{seq}\n\n{persona or '（暂无用户画像）'}"
        )
        resp = client.chat.completions.create(
            model=getenv("CHAT_MODEL", "deepseek-ai/DeepSeek-V4-Flash"),
            messages=[
                {"role": "system", "content": INSIGHT_SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
            temperature=0.9,
            max_tokens=120,
            extra_body={"thinking": {"type": "disabled"}},
        )
        choice = resp.choices[0] if getattr(resp, "choices", None) else None
        text = (getattr(choice.message, "content", None) or "").strip().strip('"')
        return text[:160] or None
    except Exception:
        return None
