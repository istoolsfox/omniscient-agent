"""回复时机决策器（Reply Decision Layer）——"类人对话"的核心。

需求：用户像跟真人一样聊天。正常对话你一句我一句；用户倾诉/连续输出时，
AI 保持倾听、不打断，等用户停顿时再回（用户发几句你一句）。

决策三态：
- reply_now : 该立即回复（正常对话）
- listening : 用户在倾诉，保持倾听，不回复（静默，等待下一条）
- nudge     : 倾诉中，但适合轻插一句（如"嗯嗯，我在听"），继续倾听

决策信号（喂给 LLM）：
- 最新消息内容与长度（长文本/情绪宣泄 = 倾诉倾向）
- 语气词与倾诉标记（"唉""我跟你讲""你知道吗""最近""说实话"…）
- 话题连续性（同一话题连续多条 = 倾诉）
- 发言节奏（距上次回复的间隔、是否连发）
"""

from __future__ import annotations

import json
import sys
from typing import Any

# openharness 是 editable 安装，包体在 src/（依赖装在 OpenHarness/.venv）
sys.path.insert(0, "/mnt/c/Users/PC/Desktop/个人项目/个人全知Agent/OpenHarness/src")

from openai import OpenAI  # noqa: E402

DECIDER_MODEL = "deepseek-v4-flash"

DECIDER_SYSTEM_PROMPT = """你是"对话节奏分析师"，负责判断一段对话里，AI 助手对用户最新这条消息应该怎么回应。

背景：用户在跟一个像真人一样的 AI 助手聊天。AI 的目标是：
- 正常聊天（你一句我一句）时，每条消息都立即回应；
- 用户在倾诉、连续输出感受时，AI 应该保持倾听、不打断，等用户停顿时再一起回应；
- 倾诉过程中，AI 偶尔可以轻插一句简短的话（如"嗯嗯，我在听"），显示自己在场。

请阅读下面的对话记录，判断对最新这条用户消息的回复时机。

规则：
1. 如果用户消息是普通问答、请求、打招呼、话题转换 → reply_now
2. 如果用户明显在倾诉/宣泄情绪/连续叙述（内容长、情绪浓、开放式、"我跟你讲"式语气、连续多条同一话题）→ listening（或 nudge）
3. 倾诉中，如果这条消息有明确的停顿感（自问、收尾、"你说呢"），或 AI 长时间没回应 → reply_now
4. nudge 仅用于"倾诉刚开始/进行中，但插一句不会打断"的场景，插话必须很短、有温度

输出严格 JSON：
{"decision": "reply_now|listening|nudge", "reason": "一句话说明判断依据", "nudge_text": "仅 nudge 时输出插话内容，其他情况为 null"}
不要输出 JSON 以外的任何内容。"""

# 倾诉倾向的快速启发式（辅助 prompt 用，不替代 LLM 判断）
LISTENING_HINTS = (
    "唉", "哎", "最近", "说实话", "我跟你讲", "你知道吗", "跟你说", "其实我",
    "真的很难受", "好累", "压力好大", "有点烦", "不知道该怎么办", "你说呢",
)


def _quick_heuristic(latest: str) -> float:
    """0~1 的倾诉倾向快速分（供决策上下文参考）。"""
    score = 0.0
    if len(latest) > 60:
        score += 0.4
    hits = sum(1 for hint in LISTENING_HINTS if hint in latest)
    score += min(hits * 0.2, 0.5)
    return min(score, 1.0)


class ReplyDecider:
    """基于 LLM 的回复时机决策器。"""

    def __init__(self, api_key: str, base_url: str = "https://api.deepseek.com/v1") -> None:
        self._client = OpenAI(api_key=api_key, base_url=base_url)

    def decide(
        self,
        *,
        recent: list[dict[str, str]],
        latest: str,
        seconds_since_last_reply: float,
    ) -> dict[str, Any]:
        """对最新用户消息做回复时机决策。

        recent: 最近对话 [{"role": "user"|"assistant", "content": ...}]（不含 latest）
        latest: 最新用户消息
        返回 {"decision", "reason", "nudge_text"}
        """
        transcript = "\n".join(
            f"{'用户' if m['role'] == 'user' else 'AI'}: {m['content']}" for m in recent[-8:]
        )
        heuristic = _quick_heuristic(latest)
        user_payload = (
            f"距上次 AI 回应约 {int(seconds_since_last_reply)} 秒\n"
            f"最新用户消息（长度 {len(latest)} 字）：{latest}\n"
            f"倾诉倾向启发式评分：{heuristic:.2f}（0=普通对话，1=强倾诉）\n\n"
            f"最近对话：\n{transcript or '(无)'}"
        )
        resp = self._client.chat.completions.create(
            model=DECIDER_MODEL,
            messages=[
                {"role": "system", "content": DECIDER_SYSTEM_PROMPT},
                {"role": "user", "content": user_payload},
            ],
            temperature=0.2,
            max_tokens=300,
            # DeepSeek 默认开启 thinking，会耗尽 max_tokens 导致 content 为空，这里关闭
            extra_body={"thinking": {"type": "disabled"}},
        )
        text = (resp.choices[0].message.content or "").strip()
        try:
            data = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
            decision = data.get("decision")
            if decision not in ("reply_now", "listening", "nudge"):
                raise ValueError(f"unknown decision: {decision}")
            return {
                "decision": decision,
                "reason": str(data.get("reason") or ""),
                "nudge_text": data.get("nudge_text") or None,
            }
        except Exception as exc:  # 解析失败降级为立即回复（宁可多回不可漏回）
            return {
                "decision": "reply_now",
                "reason": f"决策解析失败，降级立即回复: {exc}",
                "nudge_text": None,
            }
