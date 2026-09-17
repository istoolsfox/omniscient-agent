"""多用户对话服务：为 HTTP 服务提供按用户的会话状态与 ohmo 调用。

每个用户在内存中维护独立的决策上下文（recent / pending / 会话连续性），
ohmo 的调用与记忆写入全部走 users 沙箱 + 文件锁，不同用户互不可见、可并发。

分层（依赖倒置）：
- 本模块依赖 core.ports.OhmoGateway 接口，不关心回复是进程内 runtime 还是
  子进程 CLI 生成的——具体实现经 adapters.factory 注入（构造参数 gateway）；
- 测试/未来替换引擎时传入自定义网关即可，本模块零改动。

成本护栏：
- 构造时可注入 SlidingWindowRateLimiter（chat 限流）；超限抛 RateLimitedError，
  由 HTTP 层映射为 429。限流策略归本服务（业务规则），状态码归端点（表现层）。
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import conversation_history
import mood as mood_mod
import usage as usage_mod
from chat.decider import ReplyDecider
from chat.ohmo_chat import MAX_PENDING, NUDGE_MIN_INTERVAL, RECENT_CAP
from config import require_env
from core import crisis
from core.ports import KnowledgeRetriever, OhmoGateway
from core.ratelimit import SlidingWindowRateLimiter
from humanize import chunk_delays_ms, maybe_typo, split_reply, think_delay_ms
from services import knowledge_context
from users import User, append_session_log

if TYPE_CHECKING:
    from collections.abc import Iterator


class RateLimitedError(RuntimeError):
    """聊天触发限流；retry_after 为建议等待秒数。"""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"发送太频繁，请 {max(1, int(retry_after))} 秒后再试")
        self.retry_after = retry_after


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
    # 当前绑定的会话键（PG conv_id / CLI 固定 key）。切换 = 新会话语义：
    # subprocess 不再 --continue 续旧 session，decider 上下文从历史文件重载
    conv_key: str | None = None


class MultiUserChatService:
    """按用户隔离的类人对话服务。"""

    MAX_SESSIONS = 200  # 防内存缓增：超出时淘汰空闲会话（正被使用的跳过）

    def __init__(
        self,
        api_key: str | None = None,
        *,
        gateway: OhmoGateway | None = None,
        decider: ReplyDecider | None = None,
        rate_limiter: SlidingWindowRateLimiter | None = None,
        knowledge_retriever: KnowledgeRetriever | None = None,
        knowledge_enabled: bool = True,
    ) -> None:
        if api_key is None:
            api_key = require_env(
                "DEEPSEEK_API_KEY",
                hint="参考 backend/.env.example 创建 backend/.env，或在环境变量中设置。",
            )
        self._api_key = api_key
        # 依赖倒置：网关由外部注入；缺省由组装点（adapters.factory）决定具体实现
        if gateway is None:
            from adapters.factory import build_default_gateway

            gateway = build_default_gateway()
        self._gateway = gateway
        self._decider = decider or ReplyDecider(api_key=self._api_key)
        self._limiter = rate_limiter
        # 知识检索：测试可注入假检索器；缺省走组装点（KNOWLEDGE_RETRIEVAL=0
        # 或语料缺失时为 None，功能整体关闭）。任何知识层失败都不影响聊天。
        if knowledge_enabled and knowledge_retriever is None:
            from adapters.factory import get_knowledge_retriever

            knowledge_retriever = get_knowledge_retriever()
        self._knowledge = knowledge_retriever if knowledge_enabled else None
        self._sessions: dict[str, ChatSession] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._registry_lock = threading.Lock()

    @contextmanager
    def _session(self, user_id: str) -> Iterator[ChatSession]:
        """取（或建）会话并持锁返回；with 退出即释放。

        不变式：驱逐发生在注册表锁内、只挑"非阻塞拿不到锁"的会话——所以
        安全yield的条件是"握着会话锁 + 注册表锁确认归属"同时成立。锁被
        别的请求持有时，必须放掉注册表锁再阻塞等（否则一次 180s 的生成
        会冻结全站所有用户），醒来后归属校验失败（被驱逐重建）就重来。
        """
        while True:
            with self._registry_lock:
                sess = self._sessions.get(user_id)
                if sess is None:
                    # 先驱逐再插入：新会话绝不能成为驱逐候选（否则自己刚建的
                    # 会话被自己驱逐，下面的锁引用直接 KeyError）
                    if len(self._sessions) >= self.MAX_SESSIONS:
                        self._evict_idle_session()
                    sess = ChatSession()
                    self._sessions[user_id] = sess
                    self._locks[user_id] = threading.RLock()
                lock = self._locks[user_id]
                if lock.acquire(blocking=False):
                    break
            lock.acquire()  # 等待期间不占用注册表锁，其他用户照常进出
            with self._registry_lock:
                valid = self._sessions.get(user_id) is sess and self._locks.get(user_id) is lock
            if valid:
                break
            lock.release()  # 等到的是已被驱逐重建的旧锁：换新身份重来
        try:
            yield sess
        finally:
            lock.release()

    def _evict_idle_session(self) -> None:
        """淘汰最早的空闲会话（锁拿不到说明正在用，跳过）。"""
        for old_id in list(self._sessions):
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
        return pending[-MAX_PENDING:] if len(pending) > MAX_PENDING else pending

    def chat(self, user: User, message: str, conv_key: str | None = None) -> dict[str, Any]:
        """处理一条用户消息，返回 {decision, ok, reply, pending, ...}。

        conv_key：会话键（PG conv_id；None=无会话存储的裸调用）。
        同键 → 续传该会话历史（inproc restore + decider 上下文）；
        换键 → 新会话语义，不引用旧会话内容。
        """
        # NUL 字节会让 subprocess 参数构造直接抛 ValueError，入口统一剥掉
        message = message.strip().replace("\x00", "")
        if not message:
            return {"decision": "empty", "ok": True, "reply": None, "pending": 0}

        # 危机识别先行：高危消息绝不被限流挡住（求助的人最怕"歇 X 秒再发"）
        crisis_hit = crisis.detect(message)
        if self._limiter is not None and not crisis.is_high(crisis_hit):
            allowed, retry_after = self._limiter.hit(user.user_id)
            if not allowed:
                raise RateLimitedError(retry_after)

        with self._session(user.user_id) as sess:
            # 会话切换：重置连续性 + 从历史文件恢复决策上下文（服务重启后
            # decider 也能看到本会话此前的对话，不再"冷启动误判倾诉节奏"）
            if sess.conv_key != conv_key:
                sess.conv_key = conv_key
                sess.session_started = False
                sess.pending = []
                if conv_key:
                    restored = conversation_history.load(user.home, conv_key, max_messages=16)
                    sess.recent = [{"role": m["role"], "content": m["text"]} for m in restored]
            now = time.monotonic()
            gap = now - sess.last_reply_ts if sess.last_reply_ts else 0.0

            if crisis.is_high(crisis_hit):
                mode = "reply_now"
            else:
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
                query_text = merged  # 检索查询只用用户原话（不含危机/情绪提示）
                # 情绪注入：让 ohmo 带着连续的心情说话
                merged = mood_mod.inject(merged, mood_mod.load(user.home))
                # 知识注入：常驻行为手册 + 检索命中的知识段落（插在情绪之上，
                # 让稳定的手册成为 prompt 头部以吃满 DeepSeek 前缀缓存；
                # user_home 启用学科权重与 auto 自适应）
                merged = knowledge_context.augment(
                    merged, query=query_text, retriever=self._knowledge, user_home=user.home)
                # 危机陪伴守则最后前置（有危机时位于 prompt 最前端，安全最高优先）
                merged = crisis.inject(merged, crisis_hit)
                _t0 = time.monotonic()
                # 线程局部传递当前会话：inproc 网关据此加载 restore_messages。
                # 网关签名不变，subprocess/测试 stub 零感知。线程池线程复用，
                # 必须在 finally 里清掉，避免泄漏到同线程的下一个请求。
                conversation_history.set_active(user.home, conv_key)
                try:
                    ok, reply = self._gateway.generate_reply(merged, cont=sess.session_started, user=user)
                finally:
                    conversation_history.clear_active()
                gen_secs = time.monotonic() - _t0
                # 主回复耗时入用量表（此前只有 decider 等组件有延迟记录）
                usage_mod.record_usage(
                    user.user_id, "chat", model="ohmo",
                    latency_ms=int(gen_secs * 1000), detail=f"chars={len(reply) if ok else 0}",
                )
                if not ok:
                    sess.pending.append(message)  # 失败保留，下次合并重发
                    sess.pending = self._cap_pending(sess.pending)
                    return {
                        "decision": mode,
                        "ok": False,
                        "reply": reply,
                        "pending": len(sess.pending),
                        "crisis": crisis.payload(crisis_hit),
                    }
                sess.pending = []
                sess.session_started = True
                # 轮次历史落盘（用户原话 + 干净回复，不含护栏/手册注入），
                # 供同会话后续轮次 restore 与服务重启后的上下文恢复
                if conv_key:
                    conversation_history.append(user.home, conv_key, "user", message)
                    conversation_history.append(user.home, conv_key, "assistant", reply)
                sess.recent.append({"role": "assistant", "content": reply})
                if len(sess.recent) > RECENT_CAP:
                    sess.recent = sess.recent[-RECENT_CAP:]
                append_session_log(user, "assistant", reply)
                # 生成最长可达数十秒：时间戳取"回复完成时"，否则决策看到的
                # 沉默间隔被系统性放大一个生成时长，nudge 节奏失真
                sess.last_reply_ts = time.monotonic()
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
                    "crisis": crisis.payload(crisis_hit),
                }

            if mode == "nudge":
                nudge_text = decision.get("nudge_text") or "嗯嗯，我在听。"
                replied = False
                if gap >= NUDGE_MIN_INTERVAL:
                    sess.recent.append({"role": "assistant", "content": nudge_text})
                    if len(sess.recent) > RECENT_CAP:
                        sess.recent = sess.recent[-RECENT_CAP:]
                    append_session_log(user, "assistant", nudge_text)
                    sess.last_reply_ts = time.monotonic()
                    replied = True
                sess.pending.append(message)
                sess.pending = self._cap_pending(sess.pending)
                return {
                    "decision": mode,
                    "ok": True,
                    "reply": nudge_text if replied else None,
                    "pending": len(sess.pending),
                    "crisis": crisis.payload(crisis_hit),
                }

            # listening：保持倾听，不回复
            sess.pending.append(message)
            sess.pending = self._cap_pending(sess.pending)
            return {"decision": mode, "ok": True, "reply": None, "pending": len(sess.pending),
                    "crisis": crisis.payload(crisis_hit)}
