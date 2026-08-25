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

from chat.decider import ReplyDecider  # noqa: F401
from chat.ohmo_chat import NUDGE_MIN_INTERVAL, RECENT_CAP, run_ohmo
from config import require_env
from users import User, append_session_log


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

    def _session(self, user_id: str) -> tuple[ChatSession, threading.RLock]:
        with self._registry_lock:
            if user_id not in self._sessions:
                self._sessions[user_id] = ChatSession()
            if user_id not in self._locks:
                self._locks[user_id] = threading.RLock()
            return self._sessions[user_id], self._locks[user_id]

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
            )
            mode = decision["decision"]

            sess.recent.append({"role": "user", "content": message})
            if len(sess.recent) > RECENT_CAP:
                sess.recent = sess.recent[-RECENT_CAP:]
            append_session_log(user, "user", message)

            if mode == "reply_now":
                merged = "\n".join([*sess.pending, message]) if sess.pending else message
                ok, reply = run_ohmo(merged, cont=sess.session_started, user=user)
                if not ok:
                    sess.pending.append(message)  # 失败保留，下次合并重发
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
                return {"decision": mode, "ok": True, "reply": reply, "pending": 0}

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
                return {
                    "decision": mode,
                    "ok": True,
                    "reply": nudge_text if replied else None,
                    "pending": len(sess.pending),
                }

            # listening：保持倾听，不回复
            sess.pending.append(message)
            return {"decision": mode, "ok": True, "reply": None, "pending": len(sess.pending)}
