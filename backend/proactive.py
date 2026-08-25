"""主动性关怀（Proactive Care）——让 Agent 从"被动应答"变成"主动陪伴"。

对应《项目说明.md》具体要求 2/3：AI 根据时间主动询问（该吃饭了、该睡了），
根据用户状态决定打扰或独处，语气带一点小俏皮但不腻。

设计：
- 调度循环每 PROACTIVE_TICK_SECONDS 秒遍历所有用户，按时间窗挑选触发器；
- 触发器优先级：夜深休息 > 午餐 > 晚餐 > 早安 > 长时间沉默问候；
- 防打扰护栏（全部通过才会发）：
  1) 安静时段（缺省 23:30–07:00）一律不发；
  2) 用户正在对话中（最近 15 分钟有会话记录）不打断；
  3) 同类窗口当天只发一次；两条主动消息间隔 ≥ PROACTIVE_MIN_INTERVAL；
  4) 每日总量 ≤ PROACTIVE_DAILY_MAX。
- 消息生成：直连 DeepSeek（注入 soul.md / user.md 人格画像 + 时间上下文），
  失败降级为内置模板语，绝不因生成失败阻塞调度；
- 投递：追加写入沙箱 proactive/outbox.jsonl，CLI / HTTP 各自按行号偏移拉取。

运行：
    python backend/proactive.py --once                 # 所有用户各跑一次调度
    python backend/proactive.py --daemon               # 常驻调度（独立进程）
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import getenv  # noqa: E402

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None  # type: ignore[assignment]

OUTBOX_DIR = "proactive"
OUTBOX_FILE = "proactive/outbox.jsonl"
STATE_FILE = "proactive/state.json"

def _num(name: str, default: float) -> float:
    """读数值型环境变量；坏值回退默认并告警，不让配置错误炸掉导入。"""
    raw = getenv(name, "")
    try:
        return float(raw) if raw else default
    except ValueError:
        print(f"[proactive] 环境变量 {name}={raw!r} 不是数字，使用默认 {default}", file=sys.stderr)
        return default


# ---- 防打扰配置（可用环境变量覆盖）----
TICK_SECONDS = _num("PROACTIVE_TICK_SECONDS", 600)
MIN_INTERVAL = _num("PROACTIVE_MIN_INTERVAL", 3 * 3600)
DAILY_MAX = int(_num("PROACTIVE_DAILY_MAX", 4))
QUIET_START = _num("PROACTIVE_QUIET_START", 23.5)   # 23:30
QUIET_END = _num("PROACTIVE_QUIET_END", 7.0)        # 07:00
ACTIVE_CONV_MINUTES = 15.0     # 最近这么久内有会话记录 = 对话中，不打断
SILENCE_HOURS = _num("PROACTIVE_SILENCE_HOURS", 6)  # 白天沉默多久触发问候

# ---- 时间窗触发器：name -> (起始小时, 结束小时, 降级模板) ----
# quiet hours 之外的白天窗口；结束 < 起始表示跨零点（本组不涉及）
TRIGGERS: dict[str, tuple[float, float, str]] = {
    "morning": (6.5, 9.5, "早呀，新的一天，记得吃早饭。"),
    "lunch": (11.5, 13.5, "到饭点了，去吃点好的，别糊弄。"),
    "dinner": (17.0, 19.5, "晚饭时间啦，今天想吃点什么？"),
    "night_rest": (22.25, 23.4, "夜深了，别熬太久，早点休息。"),
}


@dataclass
class ProactiveState:
    """每用户防打扰状态（持久化在沙箱 proactive/state.json）。"""

    date: str = ""
    sent_windows: list[str] = field(default_factory=list)
    count_today: int = 0
    last_sent_ts: float = 0.0


def _load_state(user_home: Path) -> ProactiveState:
    path = user_home / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return ProactiveState(
            date=str(data.get("date") or ""),
            sent_windows=list(data.get("sent_windows") or []),
            count_today=int(data.get("count_today") or 0),
            last_sent_ts=float(data.get("last_sent_ts") or 0),
        )
    except (OSError, ValueError, json.JSONDecodeError):
        return ProactiveState()


def _save_state(user_home: Path, state: ProactiveState) -> None:
    path = user_home / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "date": state.date,
                "sent_windows": state.sent_windows,
                "count_today": state.count_today,
                "last_sent_ts": state.last_sent_ts,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def last_activity_ts(user_home: Path) -> float:
    """最近一条会话记录的时间戳（epoch）；无会话返回 0。"""
    path = user_home / "sessions" / "chat.jsonl"
    if not path.exists():
        return 0.0
    last = 0.0
    try:
        with path.open(encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                ts = row.get("ts")
                if not ts:
                    continue
                try:
                    t = datetime.fromisoformat(ts).timestamp()
                except ValueError:
                    continue
                last = max(last, t)
    except OSError:
        return 0.0
    return last


def pick_trigger(now: datetime, state: ProactiveState, activity_ts: float) -> str | None:
    """按当前时间与状态挑一个该发的触发器；不该发返回 None。

    纯函数（时钟与状态都由入参注入），方便测试。
    """
    hour = now.hour + now.minute / 60.0
    today = now.strftime("%Y-%m-%d")

    # 状态翻日：清空当日计数与窗口记录
    if state.date != today:
        state.date = today
        state.sent_windows = []
        state.count_today = 0

    # 安静时段：一律沉默
    if QUIET_START > QUIET_END:  # 跨零点的安静窗（如 23:30–07:00）
        in_quiet = hour >= QUIET_START or hour < QUIET_END
    else:
        in_quiet = QUIET_START <= hour < QUIET_END
    if in_quiet:
        return None

    # 对话中：最近有活动就不打断
    if activity_ts and (now.timestamp() - activity_ts) < ACTIVE_CONV_MINUTES * 60:
        return None

    # 全局节流：间隔与每日上限
    if state.last_sent_ts and (now.timestamp() - state.last_sent_ts) < MIN_INTERVAL:
        return None
    if state.count_today >= DAILY_MAX:
        return None

    # 时间窗触发器（按优先级：夜 > 午 > 晚 > 早）
    for name in ("night_rest", "lunch", "dinner", "morning"):
        start, end, _ = TRIGGERS[name]
        if start <= hour < end and name not in state.sent_windows:
            return name

    # 长时间沉默问候：白天、沉默超阈值且今天还没问过
    if (
        "silence_checkin" not in state.sent_windows
        and activity_ts
        and (now.timestamp() - activity_ts) >= SILENCE_HOURS * 3600
    ):
        return "silence_checkin"

    return None


def read_persona(user_home: Path) -> str:
    """读取沙箱里的 soul.md / user.md 作为生成上下文。"""
    parts = []
    for name in ("soul.md", "user.md"):
        p = user_home / ".ohmo" / name
        try:
            text = p.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text:
            parts.append(f"<{name}>\n{text[:1500]}\n</{name}>")
    return "\n\n".join(parts)


PROACTIVE_SYSTEM_PROMPT = """你是用户的个人 AI 伙伴（ohmo）。现在是你主动想到用户、想跟他说句话的时刻。

要求：
1. 只输出一句话，不超过 40 个字，口语化、自然、有点温度和小俏皮，但不要油腻；
2. 结合给出的时间段自然地关心（吃饭/休息/新的一天），不要生硬报时；
3. 可以参考你对用户的了解（画像），让他感觉"你记得他"；
4. 不要连续提问，不要用感叹号轰炸，不要说"作为AI"之类的话；
5. 直接输出这句话本身，不要任何前缀、引号或解释。"""


def generate_message(
    trigger: str,
    persona: str,
    api_key: str,
    base_url: str | None = None,
    model: str | None = None,
    client: Any = None,
    fallback: str = "",
) -> tuple[bool, str]:
    """调用 LLM 生成一句主动关怀；(成功?, 文本)。失败返回降级模板。"""
    window_hint = {
        "morning": "现在是早晨",
        "lunch": "现在是午餐时间",
        "dinner": "现在是晚餐时间",
        "night_rest": "现在是深夜，用户可能还在熬夜",
        "silence_checkin": "用户已经好几个小时没和你说话了，轻轻问候一下近况",
    }.get(trigger, "")
    user_payload = f"{window_hint}\n\n{persona or '（暂无用户画像）'}"

    try:
        if client is None:
            if OpenAI is None:
                raise RuntimeError("缺少 openai 包")
            client = OpenAI(
                api_key=api_key,
                base_url=base_url or getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"),
            )
        resp = client.chat.completions.create(
            model=model or getenv("CHAT_MODEL", "deepseek-v4-flash"),
            messages=[
                {"role": "system", "content": PROACTIVE_SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
            temperature=0.9,
            max_tokens=80,
            extra_body={"thinking": {"type": "disabled"}},
        )
        choice = resp.choices[0] if getattr(resp, "choices", None) else None
        text = (getattr(choice.message, "content", None) or "").strip() if choice else ""
        text = text.strip().strip('"').strip("'")
        if not text or len(text) > 120:
            raise ValueError(f"生成内容异常: {text[:40]!r}")
        return True, text
    except Exception:  # 网络/鉴权/解析失败 → 降级模板，不阻塞调度
        return False, fallback or "在想你。"


def append_outbox(user_home: Path, trigger: str, text: str, *, now: datetime | None = None) -> dict:
    """把主动消息追加到 outbox.jsonl，返回这条记录。"""
    record = {
        "id": int(time.time() * 1000),
        "ts": (now or datetime.now()).astimezone().isoformat(timespec="seconds"),
        "trigger": trigger,
        "content": text,
    }
    path = user_home / OUTBOX_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def read_outbox(user_home: Path, since_line: int = 0) -> tuple[list[dict], int]:
    """读取第 since_line 行之后的主动消息，返回 (消息列表, 新的行偏移)。"""
    path = user_home / OUTBOX_FILE
    if not path.exists():
        return [], since_line
    rows: list[dict] = []
    total = 0
    with path.open(encoding="utf-8") as fh:
        for raw in fh:
            total += 1
            if total <= since_line:
                continue
            raw = raw.strip()
            if not raw:
                continue
            try:
                rows.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
    return rows, total


def run_cycle_for_user(user_home: Path, *, api_key: str, now: datetime | None = None,
                       generate: Callable[..., tuple[bool, str]] | None = None) -> dict | None:
    """对一个用户跑一次调度判定；发了消息返回摘要，没发返回 None。

    generate 参数供测试注入假生成器。
    """
    now = now or datetime.now()
    state = _load_state(user_home)
    activity = last_activity_ts(user_home)
    trigger = pick_trigger(now, state, activity)
    if trigger is None:
        return None

    persona = read_persona(user_home)
    fallback = TRIGGERS.get(trigger, (0, 0, "在想你。"))[2]
    gen = generate or generate_message
    ok, text = gen(trigger, persona, api_key=api_key, fallback=fallback)

    with user_lock_from_home(user_home):
        # 双检：拿到锁后以沙箱里已持久化的状态为准，确认窗口没被并发消费。
        # 注意不能无脑重载覆盖 state——pick_trigger 里做的"翻日重置"会丢失，
        # 导致 date 落盘为空、同窗重复发送（曾被 MIN_INTERVAL 默认值掩盖）。
        today = now.strftime("%Y-%m-%d")
        current = _load_state(user_home)
        if current.date == today:
            if trigger in current.sent_windows:
                return None
            state = current
        # current.date != today（含首次发送）：沿用 pick_trigger 翻日后的干净 state
        record = append_outbox(user_home, trigger, text, now=now)
        state.sent_windows.append(trigger)
        state.count_today += 1
        state.last_sent_ts = now.timestamp()
        _save_state(user_home, state)

    return {"trigger": trigger, "content": text, "generated_by_llm": ok, "record": record}


def user_lock_from_home(user_home: Path):
    """基于沙箱路径构造文件锁（users.user_lock 需要 User 对象，这里直接用路径）。"""
    import contextlib
    import fcntl
    import os

    @contextlib.contextmanager
    def _lock():
        lock_path = user_home / ".lock"
        lock_path.touch(exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    return _lock()


def run_once(api_key: str, *, now_fn: Callable[[], datetime] | None = None) -> list[dict]:
    """遍历所有用户跑一轮调度，返回发送摘要列表。"""
    from users import list_users

    now_fn = now_fn or datetime.now
    sent = []
    for user in list_users():
        try:
            result = run_cycle_for_user(user.home, api_key=api_key, now=now_fn())
            if result:
                result["user"] = user.user_id
                sent.append(result)
        except Exception as exc:  # 单用户失败不影响其余
            print(f"[proactive] 用户 {user.user_id} 调度异常: {exc}", file=sys.stderr, flush=True)
    return sent


def run_daemon(api_key: str, interval: float = TICK_SECONDS) -> None:
    print(f"[proactive] 守护启动，间隔 {int(interval)} 秒（Ctrl+C 退出）")
    while True:
        try:
            for item in run_once(api_key):
                print(f"[proactive] {item['user']} [{item['trigger']}] {item['content']}", flush=True)
        except Exception as exc:
            print(f"[proactive] 调度异常: {exc}", file=sys.stderr, flush=True)
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[proactive] 守护退出")
            break


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="主动性关怀调度器")
    parser.add_argument("--once", action="store_true", help="所有用户各跑一次调度后退出")
    parser.add_argument("--daemon", action="store_true", help="常驻调度")
    parser.add_argument("--interval", type=float, default=TICK_SECONDS, help="调度间隔秒数")
    args = parser.parse_args(argv)

    from config import require_env

    try:
        api_key = require_env(
            "DEEPSEEK_API_KEY",
            hint="参考 backend/.env.example 创建 backend/.env，或在环境变量中设置。",
        )
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1

    if args.once:
        sent = run_once(api_key)
        for item in sent:
            print(json.dumps(item, ensure_ascii=False))
        print(f"完成：{len(sent)} 条主动消息")
        return 0
    if args.daemon:
        run_daemon(api_key, args.interval)
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
