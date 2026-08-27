"""ReplyDecider 决策解析与降级逻辑的单元测试（不联网，注入假客户端）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)      # backend/
_CHAT_DIR = str(Path(__file__).resolve().parent.parent / "chat")  # backend/chat/
for _p in (_BACKEND_DIR, _CHAT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from decider import ReplyDecider, _parse_decision  # noqa: E402

# 长且无倾诉标记的普通消息：确保不被启发式快路径（长度<=50 且 heuristic<0.2）截走，
# 从而真正走到"决策模型"分支，用于测试 LLM 失败/垃圾输出时的降级逻辑。
_LONG_PLAIN_MSG = (
    "这是一条特别长的普通用户消息，用来确认它不会被启发式快路径命中，"
    "所以它的字符长度必须远远超过五十个字，从而真正走到决策模型分支去生成判断结果。"
)


class _FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content


class _FakeChoice:
    def __init__(self, content: str) -> None:
        self.message = _FakeMessage(content)


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.choices = [_FakeChoice(text)]


class _FakeCompletions:
    def __init__(self, text: str) -> None:
        self._text = text

    def create(self, **kwargs: Any) -> _FakeResponse:
        return _FakeResponse(self._text)


class _FakeChat:
    def __init__(self, text: str) -> None:
        self.completions = _FakeCompletions(text)


class _RaisingCompletions:
    def create(self, **kwargs: Any) -> _FakeResponse:
        raise RuntimeError("api down")


class _RaisingChat:
    def __init__(self) -> None:
        self.completions = _RaisingCompletions()


class _RaisingOpenAI:
    def __init__(self) -> None:
        self.chat = _RaisingChat()


class _FakeOpenAI:
    def __init__(self, text: str) -> None:
        self.chat = _FakeChat(text)


class ParseDecisionTests(unittest.TestCase):
    def test_plain_json(self) -> None:
        result = _parse_decision(
            '{"decision": "reply_now", "reason": "x", "nudge_text": null}'
        )
        self.assertEqual(result["decision"], "reply_now")

    def test_json_code_fence(self) -> None:
        text = '```json\n{"decision": "listening", "reason": "在倾诉", "nudge_text": null}\n```'
        self.assertEqual(_parse_decision(text)["decision"], "listening")

    def test_uppercase_language_tag(self) -> None:
        text = '``` JSON\n{"decision": "nudge", "reason": "r", "nudge_text": "嗯嗯"}\n```'
        result = _parse_decision(text)
        self.assertEqual(result["decision"], "nudge")
        self.assertEqual(result["nudge_text"], "嗯嗯")

    def test_surrounding_prose(self) -> None:
        text = '好的，结果如下：\n{"decision": "listening", "reason": "r", "nudge_text": null}\n以上。'
        self.assertEqual(_parse_decision(text)["decision"], "listening")

    def test_invalid_decision_raises(self) -> None:
        with self.assertRaises(ValueError):
            _parse_decision('{"decision": "maybe", "reason": "r", "nudge_text": null}')

    def test_no_json_raises(self) -> None:
        with self.assertRaises(ValueError):
            _parse_decision("抱歉，我无法处理")


class DecideFallbackTests(unittest.TestCase):
    def _decider(self, text: str) -> ReplyDecider:
        return ReplyDecider(api_key="test-key", client=_FakeOpenAI(text))

    def test_valid_decision_passthrough(self) -> None:
        decider = self._decider(
            '{"decision": "listening", "reason": "在倾诉", "nudge_text": null}'
        )
        result = decider.decide(
            recent=[],
            latest="唉，最近压力好大",
            seconds_since_last_reply=0,
        )
        self.assertEqual(result["decision"], "listening")

    def test_garbage_falls_back_to_reply_now(self) -> None:
        decider = self._decider("我不是 JSON")
        result = decider.decide(
            recent=[], latest=_LONG_PLAIN_MSG, seconds_since_last_reply=0
        )
        self.assertEqual(result["decision"], "reply_now")
        self.assertIn("解析失败", result["reason"])

    def test_empty_response_falls_back(self) -> None:
        decider = self._decider("")
        result = decider.decide(
            recent=[], latest=_LONG_PLAIN_MSG, seconds_since_last_reply=0
        )
        self.assertEqual(result["decision"], "reply_now")

    def test_api_error_falls_back(self) -> None:
        decider = ReplyDecider(api_key="test-key", client=_RaisingOpenAI())
        result = decider.decide(
            recent=[], latest=_LONG_PLAIN_MSG, seconds_since_last_reply=0
        )
        self.assertEqual(result["decision"], "reply_now")
        self.assertIn("API 调用失败", result["reason"])


class FastPathTests(unittest.TestCase):
    def test_plain_short_message_skips_llm(self) -> None:
        """短且无倾诉标记的普通消息直接 reply_now，不触碰模型（走快路径）。"""
        decider = ReplyDecider(api_key="test-key", client=_RaisingOpenAI())
        result = decider.decide(recent=[], latest="你好", seconds_since_last_reply=0)
        self.assertEqual(result["decision"], "reply_now")
        self.assertIn("快路径", result["reason"])

    def test_venting_message_still_uses_llm(self) -> None:
        """含倾诉倾向的消息仍走决策模型（不被快路径截走）。"""
        decider = ReplyDecider(
            api_key="test-key",
            client=_FakeOpenAI('{"decision": "listening", "reason": "在倾诉", "nudge_text": null}'),
        )
        result = decider.decide(
            recent=[], latest="唉，最近真的好累压力好大", seconds_since_last_reply=0
        )
        self.assertEqual(result["decision"], "listening")


if __name__ == "__main__":
    unittest.main()
