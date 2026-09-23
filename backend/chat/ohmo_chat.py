"""ohmo 类人对话入口（CLI 包装器）——集成回复时机决策层 + 多用户隔离。

行为：
- 正常聊天：你一句我一句，每条立即回复（reply_now）
- 用户倾诉/连续输出：保持倾听不打断（listening），把用户消息缓存；
  等决策为 reply_now 时，把缓存的多条用户消息合并成一次发给 ohmo，
  实现"用户发几句你一句"。
- 倾诉中轻插：决策为 nudge 时，输出一句简短的插话，继续倾听。

分层说明（2026-09 重构）：
- "怎么生成回复"（进程内 runtime / 子进程 CLI、环境隔离、超时、安全过滤）
  全部下沉到 adapters/ohmo_gateway.py，本文件只保留 CLI 交互与决策循环；
- run_ohmo() 保留为薄壳（经 adapters.factory 拿默认网关），
  供 multi_user 与老调用方继续使用。

多用户：
- 每个 user_id 拥有独立沙箱（sessions/ 会话日志、.ohmo 记忆、.openharness 配置）；
- 同一用户的 ohmo 调用由网关内部的 user_lock 串行化；
- 会话记录追加到沙箱 sessions/chat.jsonl，供自主进化（backend/evolution.py）消费。

配置（backend/.env 或环境变量，详见 backend/.env.example）：
- DEEPSEEK_API_KEY：必填（决策层用）
- OHMO_BIN / OHMO_PROFILE / NUDGE_MIN_INTERVAL / OMNISCIENT_ROOT：见各模块文档
- OHMO_TIMEOUT：单次生成超时秒数（缺省 180）

运行：
    python backend/chat/ohmo_chat.py                    # 默认 local 用户
    python backend/chat/ohmo_chat.py --user alice       # 指定用户
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
_CHAT_DIR = str(Path(__file__).resolve().parent)
for _p in (_BACKEND_DIR, _CHAT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import conversation_history  # noqa: E402
import proactive  # noqa: E402
import mood as mood_mod  # noqa: E402
import music as music_mod  # noqa: E402
from adapters.factory import build_default_gateway, get_knowledge_retriever, ohmo_available  # noqa: E402
from config import getenv, require_env  # noqa: E402
from core import crisis as crisis_mod  # noqa: E402
from decider import ReplyDecider  # noqa: E402
from humanize import chunk_delays_ms, maybe_typo, split_reply  # noqa: E402
from services import knowledge_context  # noqa: E402
from users import User, append_session_log, ensure_user  # noqa: E402

NUDGE_MIN_INTERVAL = float(getenv("NUDGE_MIN_INTERVAL", "40"))
RECENT_CAP = 60  # 决策上下文上限，防止长会话无限增长
MAX_PENDING = 40  # 倾听中缓存上限：超过丢弃最旧的，防长倾诉内存无限涨（CLI/服务端共用）
PROACTIVE_POLL_SECONDS = float(getenv("PROACTIVE_POLL_SECONDS", "20"))


def run_ohmo(prompt: str, *, cont: bool, user: User) -> tuple[bool, str]:
    """生成一轮 ohmo 回复（薄壳：实际逻辑在 adapters.ohmo_gateway）。

    失败/超时不返回占位回复，避免污染对话历史。
    """
    return build_default_gateway().generate_reply(prompt, cont=cont, user=user)


def _push(recent: list[dict[str, str]], entry: dict[str, str]) -> list[dict[str, str]]:
    recent.append(entry)
    return recent[-RECENT_CAP:]


class ProactiveListener:
    """后台线程轮询主动消息 outbox，到达时打印到终端。

    CLI 的 input() 是阻塞的，线程直接打印会打断输入行——这是 dev CLI
    可接受的体验；Web 界面接入后走 HTTP 轮询，不再需要这个类。
    线程为 daemon，进程退出时自动结束。
    """

    def __init__(self, user: User) -> None:
        self._home = user.home
        self._offset = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        # 启动前先跳过历史消息，只接收本次会话期间新产生的
        _, self._offset = proactive.read_outbox(self._home)

    def _poll_loop(self) -> None:
        while not self._stop.wait(PROACTIVE_POLL_SECONDS):
            try:
                rows, total = proactive.read_outbox(self._home, self._offset)
                for row in rows:
                    print(
                        f"\nAI（主动）> {row.get('content', '')}\n",
                        file=sys.stderr,
                        flush=True,
                    )
                    print("你 > ", file=sys.stderr, flush=True)
                if total > 0:
                    # 直接跟随 total：outbox 轮转后总行数会缩回，max() 会把
                    # offset 卡在旧高位，轮转后新消息全部静默不可见
                    self._offset = total
            except Exception:
                continue  # 轮询失败静默重试

    def start(self) -> None:
        self._thread.start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="个人全知Agent 类人对话入口")
    parser.add_argument(
        "--user",
        default=os.environ.get("OMNISCIENT_USER") or "local",
        help="用户 ID（缺省 local；不存在则自动创建沙箱）",
    )
    args = parser.parse_args(argv)

    try:
        api_key = require_env(
            "DEEPSEEK_API_KEY",
            hint="参考 backend/.env.example 创建 backend/.env，或在环境变量中设置。",
        )
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1

    if not ohmo_available():
        print(
            f"找不到 ohmo 可执行文件：{os.environ.get('OHMO_BIN', 'ohmo')}\n"
            "请先按 docs/OHMO_SETUP.md 安装 OpenHarness，或用 OHMO_BIN 指定路径。",
            file=sys.stderr,
        )
        return 1

    try:
        user = ensure_user(args.user)
    except Exception as exc:
        print(f"用户初始化失败：{exc}", file=sys.stderr)
        return 1

    decider = ReplyDecider(api_key=api_key)
    knowledge_retriever = get_knowledge_retriever()  # 语料缺失/KNOWLEDGE_RETRIEVAL=0 → None
    recent: list[dict[str, str]] = []  # 决策上下文（最近对话）
    pending: list[str] = []            # 倾听中缓存的用户消息
    last_reply_ts = 0.0                # 上次 AI 回复时间（决策用）
    session_started = False

    print(f"个人全知Agent [user: {user.user_id}] —— 类人对话模式（直接说，我在听；输入 /quit 退出）\n")

    # 主动性关怀：后台线程接收调度器推送的问候消息（backend/proactive.py）
    ProactiveListener(user).start()

    while True:
        try:
            line = input("你 > ").strip().replace("\x00", "")  # NUL 会让子进程参数构造炸掉
        except (EOFError, KeyboardInterrupt):
            print("\n再见，随时来找我。")
            break

        if not line:
            continue
        if line in ("/quit", "/exit", "退出"):
            print("再见，随时来找我。")
            break

        now = time.monotonic()
        gap = now - last_reply_ts if last_reply_ts else 0.0

        # 危机识别先行：高危时绝不倾听/插话（安全优先于拟人节奏）
        crisis_hit = crisis_mod.detect(line)
        if crisis_mod.is_high(crisis_hit):
            mode = "reply_now"
        else:
            # 1. 回复时机决策（基于最新消息之前的历史）
            decision = decider.decide(
                recent=recent[-8:],
                latest=line,
                seconds_since_last_reply=gap,
            )
            mode = decision["decision"]

        # 用户消息统一先入决策上下文与沙箱会话日志，保证历史完整
        recent = _push(recent, {"role": "user", "content": line})
        append_session_log(user, "user", line)

        # 2. 按决策处理
        if mode == "reply_now":
            # 把缓存的多句 + 当前句合并，一次发给 ohmo（多句一答）
            merged = "\n".join([*pending, line]) if pending else line
            query_text = merged  # 检索查询只用用户原话
            # 情绪注入：让 ohmo 带着连续的心情说话
            merged = mood_mod.inject(merged, mood_mod.load(user.home))
            # 听感背景（音乐感知）：与多用户服务端同一条注入链
            merged = music_mod.inject(merged, music_mod.fresh_context_line(user.user_id))
            # 知识注入：常驻手册 + 检索命中（插在情绪之上，稳定头部吃前缀缓存；
            # user.home 启用学科权重与 auto 自适应）
            merged = knowledge_context.augment(
                merged, query=query_text, retriever=knowledge_retriever, user_home=user.home)
            # 危机陪伴守则最后前置（有危机时位于 prompt 最前端，安全最高优先）
            merged = crisis_mod.inject(merged, crisis_hit)
            # CLI 也走轮次历史（key 固定 "cli"）：inproc 据此 restore 上下文
            conversation_history.set_active(user.home, "cli")
            try:
                ok, reply = run_ohmo(merged, cont=session_started, user=user)
            finally:
                conversation_history.clear_active()
            if not ok:
                print(f"⚠ {reply}\n", file=sys.stderr)
                pending.append(line)  # 保留本轮内容，失败后下次合并重发
                pending = pending[-MAX_PENDING:]
                continue
            pending = []
            session_started = True
            conversation_history.append(user.home, "cli", "user", line)
            conversation_history.append(user.home, "cli", "assistant", reply)
            # 回复节奏拟人：分几条打印，中间留"打字间隔"
            chunks, _ = maybe_typo(split_reply(reply))
            print(f"AI > {chunks[0]}\n")
            for c, d in zip(chunks[1:], chunk_delays_ms(chunks)):
                time.sleep(min(d, 1000) / 1000)
                print(f"AI > {c}\n")
            if crisis_mod.is_high(crisis_hit):
                print(f"❤ {crisis_mod.hotline_line()}\n", file=sys.stderr)
            recent = _push(recent, {"role": "assistant", "content": reply})
            append_session_log(user, "assistant", reply)
            last_reply_ts = time.monotonic()  # 生成完成后计时，沉默间隔不被生成时长放大
            mood_mod.update_async(user.home, api_key, [m["content"] for m in recent[-6:]])

        elif mode == "nudge":
            # 倾诉中轻插一句（有间隔限制），继续倾听
            nudge_text = decision.get("nudge_text") or "嗯嗯，我在听。"
            if gap >= NUDGE_MIN_INTERVAL:
                print(f"AI > {nudge_text}\n")
                recent = _push(recent, {"role": "assistant", "content": nudge_text})
                append_session_log(user, "assistant", nudge_text)
                last_reply_ts = time.monotonic()
            pending.append(line)
            pending = pending[-MAX_PENDING:]
            print(f"（正在倾听…已缓存 {len(pending)} 条）", file=sys.stderr)

        else:  # listening：保持倾听，不回复
            pending.append(line)
            pending = pending[-MAX_PENDING:]
            print(f"（正在倾听…已缓存 {len(pending)} 条）", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
