"""回复节奏拟人——让 ohmo 的回复像真人一样"想一下、分几条发"。

真人发消息的特征（对照机器人的"瞬间一大块"）：
1. 有思考停顿：越复杂的问题停得越久；
2. 分几条气泡发：一段话会拆成 2~3 条短消息；
3. 偶尔打错字再更正：低概率（默认 2%），更正时补一条"*打错了：…"。

本模块只做纯计算（拆分/延迟/错字），不碰网络，方便单测。
服务端把 chunks/delays 附在响应里，Web/CLI 按节奏渲染。
"""

from __future__ import annotations

import random
import re

_SENTENCE_RE = re.compile(r"(?<=[。！？!?；;\n])")
_TYPO_PROBABILITY = 0.02


def split_reply(text: str, *, max_chunks: int = 3, target_len: int = 80) -> list[str]:
    """把回复拆成 1~max_chunks 条气泡（短回复不拆）。

    保真约束："".join(chunks) == text——保留原始换行/空白，
    否则 markdown 列表会被压成一行（实测踩过）。
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= target_len:
        return [text]
    # 不 strip、不丢段：独立成段的 "\n" 也保留，拼接后与原文完全一致
    parts = [p for p in _SENTENCE_RE.split(text) if p]
    if len(parts) <= 1:
        return [text]
    # 贪心合并：尽量均匀分成 2~3 条，每条接近 target_len
    n_chunks = min(max_chunks, max(2, round(len(text) / target_len)))
    per = len(text) / n_chunks
    chunks: list[str] = []
    cur = ""
    for p in parts:
        if cur and len(cur) + len(p) > per + 12 and len(chunks) < n_chunks - 1:
            chunks.append(cur)
            cur = p
        else:
            cur += p
    if cur:
        chunks.append(cur)
    return chunks or [text]


def think_delay_ms(text: str, energy: float = 0.5, rng: random.Random | None = None) -> int:
    """首条气泡前的"思考时间"：文本越长想越久，能量高时反应更快。"""
    rng = rng or random.Random()
    base = 700 + min(len(text) * 28, 2600)
    jitter = rng.randint(0, 700)
    factor = 0.7 + (1 - max(0.0, min(1.0, energy))) * 0.6  # 累的时候想更久
    # 上限 1800ms：拟人停顿只做"点缀"，不叠加在真实生成耗时之上（用户等生成已经够久）
    return int(min(base * factor + jitter, THINK_DELAY_CAP_MS))


# 拟人延迟上限（毫秒）。原值 think 4200 / 气泡间隔 1900 太重——用户抱怨回复慢的
# 主要来源之一；拟人节奏保留，但总量收紧。
THINK_DELAY_CAP_MS = 1800
CHUNK_DELAY_CAP_MS = 1200


def chunk_delays_ms(chunks: list[str], rng: random.Random | None = None) -> list[int]:
    """气泡之间的"打字间隔"（不含第一条前的思考时间）。"""
    rng = rng or random.Random()
    return [min(450 + len(c) * 16 + rng.randint(0, 350), CHUNK_DELAY_CAP_MS) for c in chunks[1:]]


def maybe_typo(chunks: list[str], rng: random.Random | None = None,
               probability: float = _TYPO_PROBABILITY) -> tuple[list[str], str | None]:
    """低概率把某条气泡里相邻两个字对调，并在其后补一条更正。

    返回 (新气泡列表, 被更正的原句)。条件不满足时原样返回。
    """
    rng = rng or random.Random()
    if rng.random() >= probability:
        return chunks, None
    candidates = [i for i, c in enumerate(chunks) if len(c) >= 8]
    if not candidates:
        return chunks, None
    idx = rng.choice(candidates)
    chunk = chunks[idx]
    # 找一对可交换的相邻汉字（避免标点/空白）
    pairs = [i for i in range(len(chunk) - 1)
             if chunk[i].isalnum() and chunk[i + 1].isalnum()
             and not chunk[i].isascii() and not chunk[i + 1].isascii()]
    if not pairs:
        return chunks, None
    pos = rng.choice(pairs)
    typoed = chunk[:pos] + chunk[pos + 1] + chunk[pos] + chunk[pos + 2:]
    out = chunks[:idx] + [typoed, f"*打错了：{chunk}"] + chunks[idx + 1:]
    return out, chunk
