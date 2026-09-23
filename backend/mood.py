"""情绪状态机——让 ohmo 有跨会话连续的"心情"。

真人是有情绪惯性的：今天聊得开心，明天见面还带着好心情；连着被吐槽，
自己也会有点低落。这个模块给每个用户维护一份持久情绪状态：

- 双维度：愉悦度 valence（-1~+1）与能量值 energy（0~1）；
- 每轮对话后由 LLM 依据最近聊天更新（后台线程，不阻塞回复）；
- 时间衰减：向中性状态回归（半衰期 12 小时），几天不聊就"平静下来"；
- 注入：把当前状态作为一句自然语言提示拼进 ohmo 的输入，
  让语气自然带上情绪，而不是明说"我现在心情很好"。

状态落盘在用户沙箱 mood/state.json，多用户互不可见。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

MOOD_FILE = "mood/state.json"
MOOD_LOCK_FILE = "mood/.lock"
HALF_LIFE_HOURS = 12.0

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)

UPDATE_SYSTEM_PROMPT = """你是 ohmo 的情绪调节器。根据最近的聊天内容，更新 ohmo 当前的心情。

输出严格 JSON：
{"valence": -1.0到1.0的小数(负=低落,正=愉悦), "energy": 0.0到1.0的小数(低=疲惫,高=兴奋), "note": "一句话说明原因(15字内)"}
只输出 JSON。"""


@dataclass
class MoodState:
    valence: float = 0.0      # -1 低落 ~ +1 愉悦
    energy: float = 0.5       # 0 疲惫 ~ 1 兴奋
    note: str = ""            # 一句话原因
    updated_at: str = ""      # ISO 时间戳

    def to_dict(self) -> dict:
        return {"valence": round(self.valence, 3), "energy": round(self.energy, 3),
                "note": self.note, "updated_at": self.updated_at}


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def mood_path(user_home: Path) -> Path:
    return user_home / MOOD_FILE


@contextlib.contextmanager
def state_lock(user_home: Path):
    """跨进程互斥：串行化"读当前状态 → 更新 → 写回"整个临界区。

    没有它，两个后台更新线程会各自 load→(LLM 数秒)→save，
    后落盘者覆盖先落盘者，丢一次情绪更新。
    """
    path = user_home / MOOD_LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = None
    try:
        import fcntl

        fh = open(path, "a+")
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
    except ImportError:
        # Windows：退化为进程内互斥（单进程部署可接受）
        yield
    except OSError:
        # 锁文件不可用：降级为无锁，情绪更新是增强项不该因此失败
        yield
    finally:
        if fh is not None and not fh.closed:
            try:
                fh.close()
            except OSError:
                pass


def load(user_home: Path, *, now: datetime | None = None) -> MoodState:
    """读取并应用时间衰减。文件缺失/损坏返回中性状态。"""
    from config import now_local

    now = now or now_local()
    state = MoodState()
    try:
        data = json.loads(mood_path(user_home).read_text(encoding="utf-8"))
        state = MoodState(
            valence=_clamp(float(data.get("valence", 0)), -1, 1),
            energy=_clamp(float(data.get("energy", 0.5)), 0, 1),
            note=str(data.get("note") or "")[:60],
            updated_at=str(data.get("updated_at") or ""),
        )
    except (OSError, ValueError, json.JSONDecodeError):
        return state
    # 时间衰减：向中性回归（容忍 updated_at 新旧格式混用导致的类型异常）
    if state.updated_at:
        try:
            hours = max(0.0, (now - datetime.fromisoformat(state.updated_at)).total_seconds() / 3600)
            k = 0.5 ** (hours / HALF_LIFE_HOURS)
            state.valence *= k
            state.energy = 0.5 + (state.energy - 0.5) * k
        except (ValueError, TypeError):
            pass
    return state


def save(user_home: Path, state: MoodState, *, now: datetime | None = None) -> None:
    from config import now_local

    now = now or now_local()
    state.updated_at = state.updated_at or now.isoformat(timespec="seconds")
    path = mood_path(user_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 唯一临时名：固定 .tmp 会让并发写互相截断后 replace 出交错内容
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)  # 原子替换，读方永远看到完整 JSON


def describe(state: MoodState) -> str:
    """把情绪状态翻译成给 LLM 的自然语言提示。

    采用 Russell 情绪环状模型（circumplex of affect，IAPS 数据集同款坐标系）
    的象限命名法：愉悦度×能量值 组合出复合情绪词，避免"低落却精力充沛"
    这种对角矛盾的拼贴表述（那其实是"烦躁"）。详见 docs/MOOD_CIRCUMPLEX.md。
    """
    v, e = state.valence, state.energy
    if v >= 0.1:
        if e >= 0.65:
            mood = "心情挺好，兴致正浓"
        elif e >= 0.35:
            mood = "心情不错"
        else:
            mood = "平静又放松，有点惬意的慵懒"
    elif v > -0.1:
        if e >= 0.65:
            mood = "情绪平稳，但有点亢奋"
        elif e >= 0.35:
            mood = "心情平静"
        else:
            mood = "平静，就是有点倦"
    elif v > -0.3:
        if e >= 0.65:
            mood = "心里有点堵，烦躁不安"
        elif e >= 0.35:
            mood = "有点低落"
        else:
            mood = "有点低落，提不起劲"
    else:
        if e >= 0.65:
            mood = "情绪很差，坐立难安"
        elif e >= 0.35:
            mood = "情绪比较低落"
        else:
            mood = "疲惫又低落"
    note = f"（{state.note}）" if state.note else ""
    return f"{mood}{note}"


def inject(prompt: str, state: MoodState) -> str:
    """把情绪状态作为前缀提示注入 ohmo 输入（中性状态不打扰）。"""
    if abs(state.valence) < 0.08 and 0.35 <= state.energy <= 0.65 and not state.note:
        return prompt
    return f"（你此刻的状态：{describe(state)}。让语气自然带上这一点，不要明说。）\n\n{prompt}"


def parse_update(text: str, current: MoodState) -> MoodState:
    """从 LLM 输出解析新情绪；解析失败返回原状态。"""
    try:
        match = _JSON_RE.search(text or "")
        if not match:
            raise ValueError("no json")
        data = json.loads(match.group(0))
        return MoodState(
            valence=_clamp(float(data["valence"]), -1, 1),
            energy=_clamp(float(data["energy"]), 0, 1),
            note=str(data.get("note") or "")[:60],
        )
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return current


def update_async(user_home: Path, api_key: str, recent: list[str],
                 base_url: str | None = None, client: Any = None) -> None:
    """后台线程更新情绪（LLM 调用失败静默保留旧状态）。

    走 core.bgtasks 有上限派发：突发流量下不再线程每事件无界 spawn。"""
    from core.bgtasks import spawn as spawn_bg

    spawn_bg(_job_thread(user_home, api_key, recent, base_url, client), name="mood-update")


def _job_thread(user_home: Path, api_key: str, recent: list[str],
                base_url: str | None, client: Any):
    def _job() -> None:
        try:
            from config import getenv

            cli = client  # 局部重命名：直接赋值 client 会触发 UnboundLocalError（闭包陷阱）
            if cli is None:
                from openai import OpenAI
                # flock 全程包住 LLM 调用：不设超时的话锁可被占 10 分钟，
                # 后续更新线程全部堆积——超时是这条链路的呼吸阀
                cli = OpenAI(
                    api_key=api_key,
                    base_url=base_url or getenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1"),
                    timeout=30, max_retries=1,
                )
            # 读→LLM→写全程持锁：避免与另一轮更新的 load/save 交错丢更新
            with state_lock(user_home):
                current = load(user_home)
                transcript = "\n".join(t[-200:] for t in recent[-6:])
                resp = cli.chat.completions.create(
                    model=getenv("CHAT_MODEL", "deepseek-ai/DeepSeek-V4-Flash"),
                    messages=[
                        {"role": "system", "content": UPDATE_SYSTEM_PROMPT},
                        {"role": "user", "content":
                            f"当前情绪：valence={current.valence}, energy={current.energy}（{describe(current)}）\n"
                            f"最近聊天：\n{transcript or '（无）'}"},
                    ],
                    temperature=0.3,
                    max_tokens=120,
                    extra_body={"thinking": {"type": "disabled"}},
                )
                choice = resp.choices[0] if getattr(resp, "choices", None) else None
                text = (getattr(choice.message, "content", None) or "").strip()
                new_state = parse_update(text, current)
                # 平滑过渡：不要一次跳变太猛
                new_state.valence = _clamp(current.valence * 0.4 + new_state.valence * 0.6, -1, 1)
                new_state.energy = _clamp(current.energy * 0.4 + new_state.energy * 0.6, 0, 1)
                save(user_home, new_state)
        except Exception:
            pass  # 情绪更新是增强项，失败不影响对话

    return _job
