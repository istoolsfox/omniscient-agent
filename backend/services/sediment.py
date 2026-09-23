"""沉淀管线：滚动摘要 + 稳定事实/未来事件提取（从 server.py 抽出，职责内聚）。

流程（每 N 条用户消息触发一次，后台线程执行）：
1. 摘要：最近 recent_n 条之前的旧消息 与已有摘要 合并压缩为 ≤200 字；
2. 提取：从"上次沉淀水位线之后"的新消息里，一次 LLM 调用同时提取——
   稳定事实 → 记忆层候选（conversations.remember_facts）；
   未来事件（面试/搬家/考试…含日期）→ user_events 表（事件型主动关怀）。

修掉的 P2 问题（旧版窗口数学）：
旧版按 `user_msg_count // n * 2 + 1` 反推消息 id 窗口，隐含"每条用户消息
恰好产生 2 行"的假设——listening 多句合并 / nudge / 回复失败都会打破假设，
导致事实窗口重叠或遗漏。新版在 PG 里持久化"上次沉淀到的消息 id"
（sediment_state 表），窗口 = (水位线, 本次快照末尾]，与消息行数无关。

LLM 直连 DeepSeek（决策器同源）；无 key / PG 故障时各环节独立降级。
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from datetime import date
from typing import Any
from collections.abc import Callable

from config import getenv, today_local

_SEDIMENT_COOLDOWN_SECONDS = 60.0
_MAX_FACTS = 3
_MAX_EVENTS = 3
_MAX_WINDOW_ROWS = 24


def _env_int(name: str, default: int) -> int:
    """环境变量安全取整：配坏回退默认（沉淀线程是后台增强项，不该被
    CONTEXT_RECENT_MESSAGES=x 这类手误直接 ValueError 打死）。"""
    raw = getenv(name).strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        print(f"[warn] 环境变量 {name}={raw!r} 不是整数，使用默认 {default}")
        return default

SUMMARY_SYSTEM_PROMPT = (
    "你是会话摘要助手。把对话压缩为不超过200字的中文摘要，"
    "保留关键事实、结论和未尽事项。直接输出摘要正文，不要任何前缀。"
)
EXTRACT_SYSTEM_PROMPT = (
    "从对话中提取两类信息：\n"
    "1. 关于用户的稳定事实（喜好/职业/项目/习惯/关系等；"
    "用户提到喜欢的歌、歌手、音乐风格时也提取，表述如\"用户喜欢听XX的歌\"）；\n"
    "2. 用户提到的未来的具体事件（面试/搬家/考试/出行/复查/生日/约会等，必须推断出日期）；\n"
    '只输出 JSON 对象：{"facts": ["..."], "events": [{"text": "面试", "date": "YYYY-MM-DD"}]}。\n'
    '事件日期以对话里给的"今天"为基准解析相对表达（明天/下周三/月底）；'
    "没有内容的数组输出空。不要编造对话里没提的事件。"
)


def _default_client_factory() -> Any:
    from openai import OpenAI

    # 沉淀在后台线程跑，但水位线窗口内锁着会话数据：挂死的上游必须能超时
    return OpenAI(
        api_key=getenv("DEEPSEEK_API_KEY"),
        base_url=getenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1"),
        timeout=30, max_retries=1,
    )


def _search(text: str, pattern: str) -> str | None:
    m = re.search(pattern, text)
    return m.group(0) if m else None


def extract_facts_from_reply(raw: str) -> list[str]:
    """从 LLM 输出中稳健提取事实数组（纯函数，供单测）。兼容旧的纯数组输出。"""
    return extract_payload_from_reply(raw)[0]


def extract_payload_from_reply(raw: str, *, today: date | None = None) -> tuple[list[str], list[dict[str, str]]]:
    """解析提取输出 → (事实数组, 事件数组)（纯函数，供单测）。

    兼容两种格式：新 {"facts": [...], "events": [{text, date}]} 与旧纯数组。
    事件做硬校验：text 1-60 字无换行、date 可解析、落在 [今天, 今天+90]，
    不合理的一律丢弃，最多保留 3 条——LLM 幻觉出的日期绝不入库。
    """
    from user_events import sanitize_event  # 延迟导入：纯文件模块不拖累 sediment

    today = today or today_local()
    text = (raw or "").strip()
    data: Any = None
    # 依次尝试：整段直解 → 第一个 {...} → 第一个 [...]。
    # 对象必须先于数组尝试：交替正则会先命中 JSON 内部的 "["，把对象截坏。
    for candidate in (text, _search(text, r"\{[\s\S]*\}"), _search(text, r"\[[\s\S]*\]")):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
            break
        except json.JSONDecodeError:
            continue
    if data is None:
        return [], []
    facts: list[str] = []
    events: list[dict[str, str]] = []
    if isinstance(data, dict):
        raw_facts = data.get("facts")
        if isinstance(raw_facts, list):
            facts = [str(x).strip() for x in raw_facts if str(x).strip()][:_MAX_FACTS]
        raw_events = data.get("events")
        if isinstance(raw_events, list):
            for ev in raw_events:
                clean = sanitize_event(ev, today)
                if clean:
                    events.append(clean)
                if len(events) >= _MAX_EVENTS:
                    break
    elif isinstance(data, list):
        facts = [str(x).strip() for x in data if str(x).strip()][:_MAX_FACTS]
    return facts, events


class SedimentService:
    """会话沉淀：对单个会话执行一次"摘要滚动 + 事实提取"。"""

    def __init__(
        self,
        *,
        client_factory: Callable[[], Any] | None = None,
        model: str | None = None,
    ) -> None:
        self._client_factory = client_factory or _default_client_factory
        self._model = model or getenv("CHAT_MODEL", "deepseek-chat")

    # ---------- 水位线（持久化，窗口数学的唯一真相） ----------

    @staticmethod
    def _ensure_table(conn: Any) -> None:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS sediment_state (
                   conversation_id UUID PRIMARY KEY,
                   last_msg_id BIGINT NOT NULL DEFAULT 0,
                   updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
               )"""
        )
        # 摘要独立水位线（增量合并用）：老库懒加列，幂等
        conn.execute(
            "ALTER TABLE sediment_state ADD COLUMN IF NOT EXISTS summary_msg_id BIGINT NOT NULL DEFAULT 0"
        )

    def get_watermark(self, conv_id: str) -> int:
        import conversations as cv

        with cv.pool().connection() as conn:
            self._ensure_table(conn)
            row = conn.execute(
                "SELECT last_msg_id FROM sediment_state WHERE conversation_id=%s", (conv_id,)
            ).fetchone()
        return int(row["last_msg_id"]) if row else 0

    def set_watermark(self, conv_id: str, last_msg_id: int) -> None:
        import conversations as cv

        with cv.pool().connection() as conn:
            self._ensure_table(conn)
            conn.execute(
                """INSERT INTO sediment_state (conversation_id, last_msg_id)
                   VALUES (%s, %s)
                   ON CONFLICT (conversation_id)
                   DO UPDATE SET last_msg_id = EXCLUDED.last_msg_id, updated_at = now()""",
                (conv_id, last_msg_id),
            )

    def _get_summary_mark(self, conv_id: str) -> int:
        import conversations as cv

        with cv.pool().connection() as conn:
            self._ensure_table(conn)
            row = conn.execute(
                "SELECT summary_msg_id FROM sediment_state WHERE conversation_id=%s", (conv_id,)
            ).fetchone()
        return int(row["summary_msg_id"]) if row else 0

    def _set_summary_mark(self, conv_id: str, msg_id: int) -> None:
        import conversations as cv

        with cv.pool().connection() as conn:
            self._ensure_table(conn)
            conn.execute(
                """INSERT INTO sediment_state (conversation_id, summary_msg_id)
                   VALUES (%s, %s)
                   ON CONFLICT (conversation_id)
                   DO UPDATE SET summary_msg_id = EXCLUDED.summary_msg_id, updated_at = now()""",
                (conv_id, msg_id),
            )

    # ---------- 主流程 ----------

    def run(self, user, conv_id: str) -> dict[str, Any]:
        import conversations as cv

        conv = cv.get_conversation(conv_id, user.user_id)
        if conv is None:
            return {"ok": False, "reason": "conversation gone"}
        if not getenv("DEEPSEEK_API_KEY"):
            return {"ok": False, "reason": "no api key"}

        client = self._client_factory()
        result: dict[str, Any] = {"ok": True, "facts": [], "summaryUpdated": False}

        self._rolling_summary(client, cv, conv_id, conv.summary, user, result)
        self._fact_extraction(client, cv, conv_id, user, result)
        return result

    def _record_usage(self, user, resp: Any, t0: float) -> None:
        try:
            import usage as usage_mod

            _u = getattr(resp, "usage", None)
            usage_mod.record_usage(
                user.user_id, "sediment", model=self._model,
                prompt_tokens=int(getattr(_u, "prompt_tokens", 0) or 0),
                completion_tokens=int(getattr(_u, "completion_tokens", 0) or 0),
                latency_ms=int((time.monotonic() - t0) * 1000),
                detail="rolling-summary-or-fact-extract",
            )
        except Exception:
            pass

    def _chat(self, client: Any, system: str, body: str, max_tokens: int,
              user=None) -> tuple[str, Any]:
        t0 = time.monotonic()
        r = client.chat.completions.create(
            model=self._model,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": body}],
            max_tokens=max_tokens,
            temperature=0.3,
        )
        self._record_usage(user, r, t0)
        return (r.choices[0].message.content or "").strip(), r

    def _rolling_summary(self, client: Any, cv: Any, conv_id: str,
                         old_summary: str, user, result: dict[str, Any]) -> None:
        """旧半段消息（除最近 recent_n 条）与已有摘要**增量**合并压缩。

        旧版每次取"除最近 N 条外的全部历史"整体重算——千条会话每次沉淀
        都千行 fetch + 全量重摘要。现在按 summary_msg_id 水位线只取
        (上次摘要位置, 当前半段末尾] 的新增段（单次上限 200 条，积压由
        后续沉淀逐次追平），与已有摘要合并。
        """
        recent_n = _env_int("CONTEXT_RECENT_MESSAGES", 12)
        summary_mark = self._get_summary_mark(conv_id)
        with cv.pool().connection() as conn:
            rows = conn.execute(
                """SELECT id, role, content FROM (
                       SELECT id, role, content FROM messages
                        WHERE conversation_id=%s AND id > %s
                        ORDER BY id DESC OFFSET %s LIMIT 200
                   ) seg ORDER BY seg.id ASC""",
                (conv_id, summary_mark, recent_n),
            ).fetchall()
        if not rows:
            return
        last_processed_id = int(rows[-1]["id"])
        old_text = "\n".join(f"{r['role']}: {str(r['content'])[:300]}" for r in rows)[:8000]
        existing = f"已有摘要：\n{old_summary}\n\n" if old_summary else ""
        try:
            summary, _resp = self._chat(client, SUMMARY_SYSTEM_PROMPT,
                                        f"{existing}新增对话：\n{old_text}", max_tokens=400,
                                        user=user)
            if summary:
                cv.update_summary(conv_id, summary)
                self._set_summary_mark(conv_id, last_processed_id)
                result["summaryUpdated"] = True
        except Exception as exc:
            print(f"[warn] 摘要生成失败: {exc}")

    def _fact_extraction(self, client: Any, cv: Any, conv_id: str,
                         user, result: dict[str, Any]) -> None:
        """窗口 = (持久化水位线, 快照末尾]；成功后推进水位线。

        一次 LLM 调用同时提取稳定事实（→ 记忆层）与未来事件（→ user_events，
        事件型主动关怀）。事件写入失败不影响水位线推进（下轮不重试事件，
        但事实/摘要不受牵连——事件关怀是增强项）。
        """
        watermark = self.get_watermark(conv_id)
        with cv.pool().connection() as conn:
            snap = conn.execute(
                "SELECT COALESCE(max(id), 0) AS m FROM messages WHERE conversation_id=%s",
                (conv_id,),
            ).fetchone()
        snapshot_max = int(snap["m"])
        if snapshot_max <= watermark:
            return
        with cv.pool().connection() as conn:
            win_rows = conn.execute(
                """SELECT id, role, content FROM messages
                    WHERE conversation_id=%s AND id > %s AND id <= %s
                      AND role IN ('user','assistant')
                    ORDER BY id ASC LIMIT %s""",
                (conv_id, watermark, snapshot_max, _MAX_WINDOW_ROWS),
            ).fetchall()
        win_text = "\n".join(f"{r['role']}: {str(r['content'])[:300]}" for r in win_rows)[:6000]
        # 水位线只推进到本批末行：硬上限截断的积压留在窗内，下轮继续，绝不跳过
        batch_end = int(win_rows[-1]["id"]) if win_rows else snapshot_max
        if not win_text:
            self.set_watermark(conv_id, snapshot_max)
            return
        today = today_local()  # 事件日期以用户视角的"今天"为基准解析相对表达
        weekday_cn = "一二三四五六日"[today.weekday()]
        body = f"今天是 {today.isoformat()}（星期{weekday_cn}）。\n\n{win_text}"
        try:
            raw, _resp = self._chat(client, EXTRACT_SYSTEM_PROMPT, body, max_tokens=300,
                                    user=user)
            facts, events = extract_payload_from_reply(raw, today=today)
            if facts:
                result["facts"] = cv.remember_facts(user.user_id, facts)
            if events:
                try:
                    from user_events import add_events

                    result["events"] = add_events(user.user_id, events, today=today)
                    if result["events"]:
                        print(f"[sediment] 记下未来事件 {result['events']} 条："
                              + "；".join(f"{e['text']}@{e['date']}" for e in events))
                except Exception as exc:
                    print(f"[warn] 事件写入失败（不影响事实/水位线）: {exc}")
            self.set_watermark(conv_id, batch_end)  # 成功才推进（只到本批末行）
        except Exception as exc:
            print(f"[warn] 事实提取失败: {exc}")  # 失败不推进水位线，下轮重取


# ---------------- 触发侧（防刷冷却） ----------------

class SedimentScheduler:
    """每 N 条用户消息 + 冷却已过 → 后台线程跑一次沉淀。

    冷却表上限淘汰最旧条目（修掉旧版 dict 无界增长）；会话删除时调用
    forget() 清理对应条目。
    """

    MAX_TRACKED = 512

    def __init__(self, service: SedimentService, cooldown: float = _SEDIMENT_COOLDOWN_SECONDS) -> None:
        self._service = service
        self._cooldown = cooldown
        self._last: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def forget(self, conv_id: str) -> None:
        with self._lock:
            self._last.pop(conv_id, None)

    def maybe_run_async(self, user, conv_id: str, *, should_sediment: Callable[[str], bool]) -> None:
        try:
            if not should_sediment(conv_id):
                return
        except Exception:
            return
        now = time.monotonic()
        with self._lock:
            last = self._last.get(conv_id)
            if last is not None and now - last < self._cooldown:
                return
            self._last[conv_id] = now
            self._last.move_to_end(conv_id)
            while len(self._last) > self.MAX_TRACKED:
                self._last.popitem(last=False)

        def _job() -> None:
            try:
                self._service.run(user, conv_id)
            except Exception as exc:
                print(f"[warn] 沉淀任务失败(conv={conv_id}): {exc}")

        # 有上限派发：沉淀是计数水位线驱动的最佳努力任务，并发满时本轮
        # 丢弃、下一个计数触发点补上——绝不排队阻塞聊天线程
        from core.bgtasks import spawn as spawn_bg

        spawn_bg(_job, name=f"sediment-{conv_id[:8]}")


_default_service = SedimentService()


def run_sediment(user, conv_id: str) -> dict[str, Any]:
    """兼容入口（server/老调用方）：默认服务跑一次沉淀。"""
    return _default_service.run(user, conv_id)
