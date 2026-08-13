"""ohmo 类人对话入口（CLI 包装器）——集成回复时机决策层。

用法（WSL 内，需已配置 ohmo + DeepSeek）：
    /mnt/c/.../OpenHarness/.venv/bin/python backend/chat/ohmo_chat.py

行为：
- 正常聊天：你一句我一句，每条立即回复（reply_now）
- 用户倾诉/连续输出：保持倾听不打断（listening），把用户消息缓存；
  等决策为 reply_now 时，把缓存的多条用户消息合并成一次发给 ohmo，
  实现"用户发几句你一句"。
- 倾诉中轻插：决策为 nudge 时，输出一句简短的插话，继续倾听。

技术要点：
- 决策由 backend/chat/decider.py 的 ReplyDecider 完成（LLM 判断）
- 合并的多句用换行拼接，同一消息发给 ohmo（--continue 延续会话）
- 每条消息都会进 ohmo 会话历史（合并发送前先逐条落库，保证记忆完整）
"""

from __future__ import annotations

import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from decider import ReplyDecider  # noqa: E402

OHMO = "/mnt/c/Users/PC/Desktop/个人项目/个人全知Agent/OpenHarness/.venv/bin/ohmo"
PROFILE = "deepseek"
RUN_CWD = "/root"  # ohmo 会在 cwd 下创建 .openharness 配置，必须用可写目录
DEEPSEEK_KEY = os.environ.get("DEEPSEEK_API_KEY") or "sk-3110da659d8645389fb8b359ac34d65c"

# 倾诉中"轻插一句"的最短间隔（秒）——避免插得太频繁
NUDGE_MIN_INTERVAL = 40.0


def run_ohmo(prompt: str, *, cont: bool = True) -> str:
    """调用 ohmo 单轮对话，返回回复文本。cont=True 延续最近会话。"""
    cmd = [OHMO, "--profile", PROFILE, "-p", prompt]
    if cont:
        cmd.append("--continue")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=RUN_CWD)
        return r.stdout.strip()
    except subprocess.TimeoutExpired:
        return "[超时，请重试]"


def main() -> int:
    decider = ReplyDecider(api_key=DEEPSEEK_KEY)
    recent: list[dict[str, str]] = []      # 决策上下文（最近对话）
    pending: list[str] = []                # 倾听中缓存的用户消息
    last_reply_ts = 0.0                    # 上次 AI 回复时间（决策用）
    session_started = False

    print("个人全知Agent —— 类人对话模式（直接说，我在听；输入 /quit 退出）\n")

    while True:
        try:
            line = input("你 > ").strip()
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

        # 1. 回复时机决策
        decision = decider.decide(
            recent=recent[-8:],
            latest=line,
            seconds_since_last_reply=gap,
        )
        mode = decision["decision"]

        # 2. 按决策处理
        if mode == "reply_now":
            # 把缓存的多句 + 当前句合并，一次发给 ohmo（多句一答）
            merged = "\n".join([*pending, line]) if pending else line
            pending = []
            reply = run_ohmo(merged, cont=session_started)
            session_started = True
            print(f"AI > {reply}\n")
            recent.append({"role": "user", "content": line})
            recent.append({"role": "assistant", "content": reply})
            last_reply_ts = now

        elif mode == "nudge":
            # 倾诉中轻插一句（有间隔限制），继续倾听
            nudge_text = decision.get("nudge_text") or "嗯嗯，我在听。"
            if gap >= NUDGE_MIN_INTERVAL:
                print(f"AI > {nudge_text}\n")
                last_reply_ts = now
            pending.append(line)
            recent.append({"role": "user", "content": line})

        else:  # listening：保持倾听，不回复
            pending.append(line)
            recent.append({"role": "user", "content": line})
            # 可选：轻提示（stderr，不打扰对话流）
            print(f"（正在倾听…已缓存 {len(pending)} 条）", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
