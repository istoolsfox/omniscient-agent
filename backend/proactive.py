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
import os
import random
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from collections.abc import Callable

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from config import getenv, local_tz, now_local  # noqa: E402
from users import lock_home, tail_lines  # noqa: E402

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None  # type: ignore[assignment]

OUTBOX_DIR = "proactive"
OUTBOX_FILE = "proactive/outbox.jsonl"
STATE_FILE = "proactive/state.json"

# ---- 记忆目录：与 adapters.memory_store.OhmoWorkspaceMemoryStore 同一真相源 ----
# （.ohmo 工作区 memory/——聊天 runtime、evolution 提炼、沉淀事实全在这里）
MEMORY_DIR = Path(".ohmo") / "memory"
CALLBACK_MIN_AGE_DAYS = 3.0          # 记忆至少这么旧才值得"回访"
CALLBACK_REVISIT_DAYS = 7.0          # 同一条记忆一周内不重复提起
CALLBACK_SCAN_LIMIT = 400            # 单条记忆最多读取的字符数
# ---- 会话日志（本应用自己写的沙箱日志，作息/沉默/关系阶段都从这里推）----
SESSION_LOG = Path("sessions") / "chat.jsonl"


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
    "memory_callback": (0.0, 0.0, "突然想起你之前说的事，后来怎么样了？"),
    # 事件提醒不走时间窗（日期驱动，错过窗口无法补发），模板仅作生成失败降级
    "event_reminder": (0.0, 0.0, "你之前提的那件事就要到了，准备好了吗？加油！"),
}


@dataclass
class ProactiveState:
    """每用户防打扰状态（持久化在沙箱 proactive/state.json）。"""

    date: str = ""
    sent_windows: list[str] = field(default_factory=list)
    count_today: int = 0
    count_total: int = 0  # 累计主动关怀条数（不随翻日清零）：关系阶段要的是终身信号
    last_sent_ts: float = 0.0
    callbacks: dict[str, str] = field(default_factory=dict)  # 记忆文件名 -> 最近提起日期


def _load_state(user_home: Path) -> ProactiveState:
    path = user_home / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return ProactiveState(
            date=str(data.get("date") or ""),
            sent_windows=list(data.get("sent_windows") or []),
            count_today=int(data.get("count_today") or 0),
            # 存量 state.json 没有 count_total：用 count_today 兜底，别让
            # 关系阶段信号升级时一次性清零
            count_total=max(int(data.get("count_total") or 0), int(data.get("count_today") or 0)),
            last_sent_ts=float(data.get("last_sent_ts") or 0),
            callbacks={str(k): str(v) for k, v in (data.get("callbacks") or {}).items()},
        )
    except (OSError, ValueError, json.JSONDecodeError):
        return ProactiveState()


def _save_state(user_home: Path, state: ProactiveState) -> None:
    path = user_home / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    # 原子写：直写中途崩溃会让 state.json 损坏 → 护栏（当日计数/静默窗）静默清零
    import os

    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps(
            {
                "date": state.date,
                "sent_windows": state.sent_windows,
                "count_today": state.count_today,
                "count_total": state.count_total,
                "last_sent_ts": state.last_sent_ts,
                "callbacks": state.callbacks,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def last_activity_ts(user_home: Path) -> float:
    """最近一条会话记录的时间戳（epoch）；无会话返回 0。

    只读日志末尾（chat.jsonl 会无限增长，别每次全量扫）。
    """
    path = user_home / SESSION_LOG
    last = 0.0
    for raw in tail_lines(path, max_lines=200):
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
    return last


def eligible_memory(user_home: Path, state: ProactiveState,
                    now: datetime) -> tuple[str, str] | None:
    """挑一条值得"回访"的旧记忆，返回 (标题, 内容摘要)；没有返回 None。

    条件：记忆文件至少 3 天没更新，且最近 7 天没被提起过。
    """
    mem_dir = user_home / MEMORY_DIR
    if not mem_dir.is_dir():
        return None
    candidates: list[Path] = []
    try:
        files = list(mem_dir.glob("*.md"))
    except OSError:
        return None
    for p in files:
        try:
            age_days = (now.timestamp() - p.stat().st_mtime) / 86400
        except OSError:
            continue
        if age_days < CALLBACK_MIN_AGE_DAYS:
            continue
        last = state.callbacks.get(p.stem)  # 与 run_cycle 落盘的键（stem）保持一致
        if last:
            try:
                # 旧 state.json 里的日期是 naive：跟 now 同口径（naive now 比
                # naive，aware now 按业务时区补齐），否则 aware-naive 相减 TypeError
                last_dt = datetime.fromisoformat(last)
                if last_dt.tzinfo is None and now.tzinfo is not None:
                    last_dt = last_dt.replace(tzinfo=now.tzinfo)
                if (now - last_dt).total_seconds() < CALLBACK_REVISIT_DAYS * 86400:
                    continue
            except (ValueError, TypeError):
                pass
        candidates.append(p)
    if not candidates:
        return None
    pick = random.choice(candidates)
    try:
        content = pick.read_text(encoding="utf-8")[:CALLBACK_SCAN_LIMIT].strip()
    except OSError:
        return None
    if not content:
        return None
    return pick.stem, content


def pick_trigger(now: datetime, state: ProactiveState, activity_ts: float,
                 has_callback: bool = False,
                 event: tuple[int, str, str] | None = None) -> str | None:
    """按当前时间与状态挑一个该发的触发器；不该发返回 None。

    纯函数（时钟与状态都由入参注入），方便测试。
    event：到点该提醒的用户事件 (id, kind, text)，非 None 时优先返回
    event_reminder——时间窗错过下一轮还能补，事件日期错过就永远错过。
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

    # 事件提醒：日期驱动，优先级最高（当天事件 > 前一晚"明天加油"）
    if event is not None:
        return "event_reminder"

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

    # 记忆回调："突然想起你"——优先级最低，但最有"被记住"的感觉
    if has_callback and "memory_callback" not in state.sent_windows:
        return "memory_callback"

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


def _compute_awareness(user_home: Path, now: datetime,
                       user_id: str | None = None) -> dict[str, Any]:
    """汇总作息/位置/关系阶段感知，供主动消息调语气。任何一项失败都静默降级。"""
    try:
        import awareness as aw
    except Exception:
        return {}
    try:
        # 作息：从会话日志提取活跃小时
        activity_hours = _activity_hours(user_home)
        wake = aw.wake_window(activity_hours, now)
    except Exception:
        wake = {}
    try:
        # 位置：扫描沉淀记忆/会话里的地点词
        texts = _memory_texts(user_home)
        loc = aw.current_location(texts)
    except Exception:
        loc = {"location": None, "evidence": None}
    try:
        # 位置（完整版）：用户显式开启后的 location_events → 常在地推断。
        # 文本推断优先——用户亲口说的比网格推断更准。
        if user_id:
            import locations as locations_mod

            summary = locations_mod.place_summary(user_id)
            inferred = aw.infer_place(summary)
            if inferred.get("place"):
                cn = {"home": "在家", "work": "在常在地", "out": "在外"}.get(inferred["place"], "")
                label = inferred.get("label") or ""
                loc = {"location": inferred["place"],
                       "evidence": f"{cn}{('（' + label + '）') if label else ''}"}
    except Exception:
        pass  # 未开启位置上报 / 无 PG：保持文本推断结果
    try:
        # 关系阶段
        stage = aw.relationship_stage(
            _first_seen(user_home), _message_count(user_home), _proactive_count(user_home), now
        )
    except Exception:
        stage = {}
    out: dict[str, Any] = {}
    if wake:
        out.update({"night_owl": wake.get("night_owl", False), "awake_now": wake.get("awake_now", True)})
    if loc and loc.get("location"):
        out["location"] = loc["location"]
    if stage:
        out["stage"] = stage.get("stage", "初识")
        out["tone"] = aw.stage_tone(out["stage"])
    return out


def _session_ts(user_home: Path) -> list[float]:
    """从会话日志取最后 N 条的时间戳（epoch 秒）。

    数据源是本应用自己写的 sessions/chat.jsonl（旧版读 .ohmo/sessions/session.jsonl
    ——那是 ohmo runtime 的内部文件，多数沙箱根本不存在，作息感知因此常年空转）。
    """
    ts: list[float] = []
    for raw in tail_lines(user_home / SESSION_LOG, max_lines=500):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        t = obj.get("ts")
        if not t:
            continue
        try:
            ts.append(datetime.fromisoformat(t).timestamp())
        except ValueError:
            continue
    return ts


def _activity_hours(user_home: Path) -> list[int]:
    """最近活跃的小时（按业务时区，而非服务器系统时区）。"""
    hours: list[int] = []
    for t in _session_ts(user_home):
        hours.append(datetime.fromtimestamp(t, tz=local_tz()).hour)
    return hours[-40:]


def _first_seen(user_home: Path) -> datetime | None:
    """首次相识时间：user.md 里的日期 > 会话日志最早一条（业务时区）。"""
    import re as _re

    for candidate in (user_home / ".ohmo" / "user.md", user_home / "user.md"):
        try:
            if candidate.exists():
                m = _re.search(r"(\d{4}-\d{2}-\d{2})", candidate.read_text(encoding="utf-8"))
                if m:
                    return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=local_tz())
        except Exception:
            pass
    ts = _session_ts(user_home)
    if ts:
        return datetime.fromtimestamp(min(ts), tz=local_tz())
    return None


def _message_count(user_home: Path) -> int:
    return len(tail_lines(user_home / SESSION_LOG, max_lines=10_000, max_bytes=2_097_152))


def _proactive_count(user_home: Path) -> int:
    """累计主动关怀条数（终身信号，关系阶段用）：不是"今日已发数"。"""
    try:
        state = _load_state(user_home)
        return int(getattr(state, "count_total", 0))
    except Exception:
        return 0


def _memory_texts(user_home: Path) -> list[str]:
    """位置线索来源：沉淀记忆内容 + 最近会话文本。

    修复记录：旧版对 `_session_ts()`（返回 list[float]）调用 `.get("content")`
    必然 AttributeError，导致文本位置感知整个特性静默失效；
    且扫描的 `user_home/memory` 目录并不存在（真实位置是 .ohmo/memory）。
    """
    texts: list[str] = []
    mem_dir = user_home / MEMORY_DIR
    try:
        for p in sorted(mem_dir.glob("*.md"))[:50]:
            texts.append(p.read_text(encoding="utf-8")[:1000])
    except Exception:
        pass
    for raw in tail_lines(user_home / SESSION_LOG, max_lines=200):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        content = str(obj.get("content", "")).strip()
        if content:
            texts.append(content)
    return texts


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
    *,
    awareness: dict[str, Any] | None = None,
    user_id: str | None = None,
) -> tuple[bool, str]:
    """调用 LLM 生成一句主动关怀；(成功?, 文本)。失败返回降级模板。

    awareness：可选，来自 awareness.py 的作息/位置/关系阶段感知，用于微调语气。
    """
    window_hint = {
        "morning": "现在是早晨",
        "lunch": "现在是午餐时间",
        "dinner": "现在是晚餐时间",
        "night_rest": "现在是深夜，用户可能还在熬夜",
        "silence_checkin": "用户已经好几个小时没和你说话了，轻轻问候一下近况",
        "memory_callback": "你突然想起用户之前说过的一件事（见下方记忆），自然地提起它，并关心后续进展",
        "event_reminder": "用户之前跟你提过一件近期的事（见下方），现在就快要到了：自然地提起它，给他打打气，别问东问西",
    }.get(trigger, "")
    if awareness:
        stage = awareness.get("stage", "")
        tone = awareness.get("tone", "")
        loc = awareness.get("location")
        night_owl = awareness.get("night_owl", False)
        if tone:
            window_hint += f"\n你们当前关系阶段：{stage}，{tone}。"
        if loc:
            loc_cn = {"home": "在家", "work": "在公司/加班", "travel": "出差旅行中"}.get(loc, loc)
            window_hint += f"\n用户现在位置线索：{loc_cn}，问候可贴合场景。"
        if night_owl:
            window_hint += "\n用户有熬夜习惯，深夜慰问时别只说教，温柔提醒就好。"
        if awareness.get("mood_hint"):
            window_hint += f"\n{awareness['mood_hint']}"
        if awareness.get("music_hint"):
            window_hint += f"\n{awareness['music_hint']}"
    user_payload = f"{window_hint}\n\n{persona or '（暂无用户画像）'}"

    try:
        if client is None:
            if OpenAI is None:
                raise RuntimeError("缺少 openai 包")
            # 调度循环是串行的：一次挂死（SDK 默认 600s）会拖住所有用户的这一轮
            client = OpenAI(
                api_key=api_key,
                base_url=base_url or getenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1"),
                timeout=30, max_retries=1,
            )
        resp = client.chat.completions.create(
            model=model or getenv("CHAT_MODEL", "deepseek-ai/DeepSeek-V4-Flash"),
            messages=[
                {"role": "system", "content": PROACTIVE_SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
            temperature=0.9,
            max_tokens=80,
            extra_body={"thinking": {"type": "disabled"}},
        )
        try:
            import usage as usage_mod
            _u = getattr(resp, "usage", None)
            # 不从环境兜底取 user_id：inproc 环境交换窗口期会读到被换入用户
            # 的 OMNISCIENT_USER（统计错账）——宁可记 unknown 也不张冠李戴
            usage_mod.record_usage(
                user_id or "unknown", "proactive",
                model=model or getenv("CHAT_MODEL", "deepseek-ai/DeepSeek-V4-Flash"),
                prompt_tokens=int(getattr(_u, "prompt_tokens", 0) or 0),
                completion_tokens=int(getattr(_u, "completion_tokens", 0) or 0),
                detail=f"trigger={trigger}",
            )
        except Exception:
            pass
        choice = resp.choices[0] if getattr(resp, "choices", None) else None
        text = (getattr(choice.message, "content", None) or "").strip() if choice else ""
        text = text.strip().strip('"').strip("'")
        if not text or len(text) > 120:
            raise ValueError(f"生成内容异常: {text[:40]!r}")
        return True, text
    except Exception:  # 网络/鉴权/解析失败 → 降级模板，不阻塞调度
        return False, fallback or "在想你。"


def append_outbox(user_home: Path, trigger: str, text: str, *, now: datetime | None = None) -> dict:
    """把主动消息追加到 outbox.jsonl，返回这条记录。

    超 1MB 原子轮转只留尾部 800 行：read_outbox 按行号全扫，
    文件无限增长会让每 20s 一次的轮询越扫越贵。
    """
    record = {
        "id": int(time.time() * 1000),
        "ts": (now or now_local()).astimezone().isoformat(timespec="seconds"),
        "trigger": trigger,
        "content": text,
    }
    path = user_home / OUTBOX_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        if path.stat().st_size > 1024 * 1024:
            lines = tail_lines(path, max_lines=800, max_bytes=1024 * 1024)
            if lines:
                tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
                tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.replace(tmp, path)
    except OSError:
        pass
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
                       generate: Callable[..., tuple[bool, str]] | None = None,
                       user_id: str | None = None) -> dict | None:
    """对一个用户跑一次调度判定；发了消息返回摘要，没发返回 None。

    generate 参数供测试注入假生成器。
    """
    now = now or now_local()  # 业务时区：时间窗/日界跟用户走，不跟服务器系统时区走
    state = _load_state(user_home)
    activity = last_activity_ts(user_home)
    memory = eligible_memory(user_home, state, now)

    # 事件提醒（事件型主动关怀）：PG 不可用/未配置时静默跳过，绝不拖垮调度
    event: tuple[int, str, str] | None = None
    if user_id:
        try:
            import user_events

            event = user_events.pick_due(user_id, now)
        except Exception:
            event = None

    trigger = pick_trigger(now, state, activity, has_callback=memory is not None, event=event)
    if trigger is None:
        return None
    # 事件提醒的窗口键带事件 id：同天多个事件各提各的（sent_windows 去重按键），
    # 也防同一事件被并发调度重复消费
    window_key = f"event_reminder:{event[0]}" if (trigger == "event_reminder" and event) else trigger

    if trigger == "event_reminder" and event:
        _eid, kind, etext = event
        when = "今天" if kind == "day" else "明天"
        persona = (f"<用户之前提到的一件事>\n{when}：{etext}\n</用户之前提到的一件事>\n\n"
                   + read_persona(user_home))
        fallback = f"记得你{when}要{etext}，准备好了吗？加油！"
    elif trigger == "memory_callback" and memory:
        title, content = memory
        persona = f"<一段旧记忆（标题：{title}）>\n{content}\n</一段旧记忆>\n\n{read_persona(user_home)}"
        fallback = f"突然想起你之前提过「{title}」，后来怎么样了？"
    else:
        persona = read_persona(user_home)
        fallback = TRIGGERS.get(trigger, (0, 0, "在想你。"))[2]
    gen = generate or generate_message
    _awareness = _compute_awareness(user_home, now, user_id=user_id)
    try:
        # 连续低落 → 这次问候转柔（daily_mood 不可用时无感知，照常问候）
        import daily_mood

        if daily_mood.low_mood_streak(user_id):
            _awareness["mood_hint"] = ("用户最近连着几次心情报到都是低落/烦躁，这次只轻轻陪着，"
                                       "别追问近况、别说教、别 cheer up，让他知道你在就行")
    except Exception:
        pass
    try:
        # 音乐感知：连续低沉听感 → 问候转柔并可顺着音乐聊。
        # 悲伤音乐悖论（Sachs 2015）：深夜循环伤感的歌要的是"我在"不是"开心点"
        import music

        if music.low_streak(user_id):
            _awareness["music_hint"] = (
                "用户最近几次听歌打卡都是伤感/发泄向的歌。这次问候可以顺着音乐轻轻陪——"
                "比如自然地提起那首歌，让他感觉被看见；但别追问、别说教、别劝他听点开心的"
            )
    except Exception:
        pass
    try:
        ok, text = gen(trigger, persona, api_key=api_key, fallback=fallback,
                       awareness=_awareness, user_id=user_id)
    except TypeError:
        # 测试注入的生成器可能不接受 awareness/user_id 参数 → 退回原签名
        try:
            ok, text = gen(trigger, persona, api_key=api_key, fallback=fallback)
        except Exception:
            ok, text = False, fallback
    except Exception:
        ok, text = False, fallback  # 生成器自身崩溃也降级，调度永不阻塞

    with lock_home(user_home):
        # 双检：拿到锁后以沙箱里已持久化的状态为准，确认窗口没被并发消费。
        # 注意不能无脑重载覆盖 state——pick_trigger 里做的"翻日重置"会丢失，
        # 导致 date 落盘为空、同窗重复发送（曾被 MIN_INTERVAL 默认值掩盖）。
        today = now.strftime("%Y-%m-%d")
        current = _load_state(user_home)
        if current.date == today:
            if window_key in current.sent_windows:
                return None
            # 节流复查：daemon 与手动 --once 并发跑不同 trigger 时，两边都能
            # 过窗口检查——间隔/日上限必须在锁内以最新落盘状态再判一次
            if current.last_sent_ts and (now.timestamp() - current.last_sent_ts) < MIN_INTERVAL:
                return None
            if current.count_today >= DAILY_MAX:
                return None
            state = current
        # current.date != today（含首次发送）：沿用 pick_trigger 翻日后的干净 state
        record = append_outbox(user_home, trigger, text, now=now)
        state.sent_windows.append(window_key)
        state.count_today += 1
        state.count_total += 1
        state.last_sent_ts = now.timestamp()
        if trigger == "memory_callback" and memory:
            state.callbacks[memory[0]] = today  # 用文件 stem 记录，7 天内不重复
        _save_state(user_home, state)

    # 事件提醒发出后标记已提醒（放在锁外：失败最多明天重提一次，无害）
    if trigger == "event_reminder" and event and user_id:
        try:
            import user_events

            user_events.mark_reminded(user_id, event[0], event[1])
        except Exception:
            pass

    return {"trigger": trigger, "content": text, "generated_by_llm": ok, "record": record}


def run_once(api_key: str, *, now_fn: Callable[[], datetime] | None = None) -> list[dict]:
    """遍历所有用户跑一轮调度，返回发送摘要列表。"""
    from users import list_users

    now_fn = now_fn or now_local
    sent = []
    for user in list_users():
        try:
            result = run_cycle_for_user(user.home, api_key=api_key, now=now_fn(),
                                        user_id=user.user_id)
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
        # 守护同样 exec 自锁（与 ohmo-agent 一致，OMNISCIENT_NO_EXEC=1 时生效）
        try:
            from core.execlock import install_if_configured

            install_if_configured()
        except Exception as exc:  # noqa: BLE001
            print(f"[execlock] 安装异常（忽略）: {exc!r}", flush=True)
        run_daemon(api_key, args.interval)
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
