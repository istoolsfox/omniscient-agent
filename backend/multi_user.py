"""多用户对话服务：为 HTTP 服务提供按用户的会话状态与 ohmo 调用。

每个用户在内存中维护独立的决策上下文（recent / pending / 会话连续性），
ohmo 的调用与记忆写入全部走 users.user_env 沙箱 + users.user_lock 文件锁，
不同用户互不可见、可并发。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

import mood as mood_mod
from chat.decider import ReplyDecider  # noqa: F401
from chat.ohmo_chat import NUDGE_MIN_INTERVAL, RECENT_CAP, run_ohmo
from config import require_env
from humanize import chunk_delays_ms, maybe_typo, split_reply, think_delay_ms
from users import User, append_session_log

# 真实生成耗时达到该阈值后，拟人"思考停顿"压缩到 THINK_CAP_AFTER_WAIT_MS——
# 生成等待本身已是"思考感"，不应再叠加纯表演延迟（回复慢投诉的主要来源之一）。
REAL_THINK_SKIP_SECS = 3.0
THINK_CAP_AFTER_WAIT_MS = 600


@dataclass
class ChatSession:
    """单个用户的对话状态（服务进程内）。"""

    recent: list[dict[str, str]] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    last_reply_ts: float = 0.0
    session_started: bool = False


class MultiUserChatService:
    """按用户隔离的类人对话服务。"""

    def __init__(self, api_key: str | None = None) -> None:
        self._api_key = api_key or require_env(
            "DEEPSEEK_API_KEY",
            hint="参考 backend/.env.example 创建 backend/.env，或在环境变量中设置。",
        )
        self._decider = ReplyDecider(api_key=self._api_key)
        self._sessions: dict[str, ChatSession] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._registry_lock = threading.Lock()

    MAX_SESSIONS = 200  # 防内存缓增：超出时淘汰空闲会话（正被使用的跳过）
    MAX_PENDING = 40    # 倾听中缓存的最大条数：超过上限丢弃最旧的，防 long-listening 内存无限涨（M1）

    def _session(self, user_id: str) -> tuple[ChatSession, threading.RLock]:
        with self._registry_lock:
            if user_id not in self._sessions:
                self._sessions[user_id] = ChatSession()
                self._locks[user_id] = threading.RLock()
                if len(self._sessions) > self.MAX_SESSIONS:
                    self._evict_idle_session()
            return self._sessions[user_id], self._locks[user_id]

    def _evict_idle_session(self) -> None:
        """淘汰最早的空闲会话（锁拿不到说明正在用，跳过）。"""
        for old_id in list(self._sessions):
            if old_id not in self._locks:
                self._sessions.pop(old_id, None)
                continue
            lock = self._locks[old_id]
            if lock.acquire(blocking=False):
                try:
                    self._sessions.pop(old_id, None)
                    self._locks.pop(old_id, None)
                finally:
                    lock.release()
                return

    def _cap_pending(self, pending: list[str]) -> list[str]:
        """pending 超过上限时丢弃最旧的消息，防无限增长（M1）。"""
        return pending[-self.MAX_PENDING:] if len(pending) > self.MAX_PENDING else pending

    def chat(self, user: User, message: str) -> dict[str, Any]:
        """处理一条用户消息，返回 {decision, ok, reply, pending, ...}。"""
        message = message.strip()
        if not message:
            return {"decision": "empty", "ok": True, "reply": None, "pending": 0}

        sess, lock = self._session(user.user_id)
        with lock:
            now = time.monotonic()
            gap = now - sess.last_reply_ts if sess.last_reply_ts else 0.0

            decision = self._decider.decide(
                recent=sess.recent[-8:],
                latest=message,
                seconds_since_last_reply=gap,
                user_id=user.user_id,
            )
            mode = decision["decision"]

            sess.recent.append({"role": "user", "content": message})
            if len(sess.recent) > RECENT_CAP:
                sess.recent = sess.recent[-RECENT_CAP:]
            append_session_log(user, "user", message)

            if mode == "reply_now":
                merged = "\n".join([*sess.pending, message]) if sess.pending else message
                # 情绪注入：让 ohmo 带着连续的心情说话
                merged = mood_mod.inject(merged, mood_mod.load(user.home))
                _t0 = time.monotonic()
                ok, reply = run_ohmo(merged, cont=sess.session_started, user=user)
                gen_secs = time.monotonic() - _t0
                if not ok:
                    sess.pending.append(message)  # 失败保留，下次合并重发
                    sess.pending = self._cap_pending(sess.pending)
                    return {
                        "decision": mode,
                        "ok": False,
                        "reply": reply,
                        "pending": len(sess.pending),
                    }
                sess.pending = []
                sess.session_started = True
                sess.recent.append({"role": "assistant", "content": reply})
                if len(sess.recent) > RECENT_CAP:
                    sess.recent = sess.recent[-RECENT_CAP:]
                append_session_log(user, "assistant", reply)
                sess.last_reply_ts = now
                # 后台更新情绪状态（LLM，失败静默），让心情跨轮连续
                mood_mod.update_async(
                    user.home, self._api_key, [m["content"] for m in sess.recent[-6:]]
                )
                # 回复节奏拟人：拆气泡 + 思考延迟（低概率错字由 maybe_typo 处理）
                chunks, _ = maybe_typo(split_reply(reply))
                mood_now = mood_mod.load(user.home)
                think_ms = think_delay_ms(reply, mood_now.energy)
                # 真实生成已让用户等了 ≥REAL_THINK_SKIP_SECS：拟人"思考停顿"不再
                # 叠加（只留一小段停顿感），否则感知延迟是"生成 + 表演"双重叠加。
                if gen_secs >= REAL_THINK_SKIP_SECS:
                    think_ms = min(think_ms, THINK_CAP_AFTER_WAIT_MS)
                return {
                    "decision": mode,
                    "ok": True,
                    "reply": reply,
                    "chunks": chunks,
                    "think_ms": think_ms,
                    "chunk_delays": chunk_delays_ms(chunks),
                    "pending": 0,
                    "mood": mood_mod.describe(mood_now),
                }

            if mode == "nudge":
                nudge_text = decision.get("nudge_text") or "嗯嗯，我在听。"
                replied = False
                if gap >= NUDGE_MIN_INTERVAL:
                    sess.recent.append({"role": "assistant", "content": nudge_text})
                    if len(sess.recent) > RECENT_CAP:
                        sess.recent = sess.recent[-RECENT_CAP:]
                    append_session_log(user, "assistant", nudge_text)
                    sess.last_reply_ts = now
                    replied = True
                sess.pending.append(message)
                sess.pending = self._cap_pending(sess.pending)
                return {
                    "decision": mode,
                    "ok": True,
                    "reply": nudge_text if replied else None,
                    "pending": len(sess.pending),
                }

            # listening：保持倾听，不回复
            sess.pending.append(message)
            sess.pending = self._cap_pending(sess.pending)
            return {"decision": mode, "ok": True, "reply": None, "pending": len(sess.pending)}
