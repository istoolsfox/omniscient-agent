"""危机信号识别与求助路由——心理陪伴产品的安全底线。

设计原则：
- 只做"识别 + 转介"，不做诊断：判断用户消息是否含自伤/自杀意念或极端绝望信号，
  高危时（1）聊天链路跳过倾听决策立即回应——危机面前，"多句一答"的拟人节奏
  必须给安全让路；（2）在给 ohmo 的提示里注入陪伴守则；（3）把求助渠道
  确定性地附给前端渲染卡片——**绝不依赖 LLM 自觉说出热线**。
- 纯函数、零依赖、可穷举测试；口语误报（"累死了/想死你了/你去死吧"）先剥离再匹配。
- 阈值宁可保守（漏报的代价远大于误报），但口语排除表要维护。

分层：属于 core/（策略），被 multi_user（对话编排）与 chat/ohmo_chat（CLI）调用。
"""

from __future__ import annotations

import re

# ---------- 高危：明确的自杀/自伤意念、计划或手段 ----------
_HIGH_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p) for p in (
        r"(想|要|打算|准备|计划|决定)[^。\n，,]{0,8}?(自杀|轻生|自残|自伤|割腕|跳楼|跳桥|跳下去|烧炭|上吊|吞[药安眠])",
        r"(了结|结束)(自己|这条命|这一切|生命|余生)",
        r"不想活[了呢嘛吧啊]?",          # "不想活了"
        r"想(去)?死(?!你)",              # "想死/想去死"（"想死你了"已先被剥离）
        r"让我(去)?死(吧)?",
        r"(一心?求死|求死心切)",
        r"(安眠药|药)[^。\n]{0,6}(一次)?(全)?(吃|吞|囤)[^。\n]{0,4}(下|光|完)?(?=.*离开|.*结束)",  # 备药求去
    )
)

# ---------- 中危：强烈绝望/负担感/消失念头（不必然危机，但值得转柔） ----------
_MEDIUM_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p) for p in (
        r"撑不下去",
        r"活不下去",
        r"(觉得?自己|我)(是|就是|只是)?(个)?(负担|累赘|废物|多余的)",
        r"想消失",
        r"没有我[^。\n]{0,8}(会)?更好",
        r"活着(真的|实在)?(好|太)?(累|难|苦)",        # "活着好累/真的太难"（"活着不累"不匹配）
        r"活着(真的|实在|太|好)?(没意思|没有意思)",
        r"生不如死",
        r"一切[^。\n]{0,4}没(有)?(意义|希望|盼头)",
        r"(全世界|所有人)都(不要|讨厌|抛弃)我",
        r"(每天|天天|晚上)都(想)?哭[^。\n]{0,6}(停不下来|止不住)",
        r"(拿刀|用刀)[^。\n]{0,6}(割|划)",            # 自伤行为的陈述
        r"割了?(腕|自己|手)",
    )
)

# ---------- 口语剥离：匹配前先替换掉，避免"累死了"之类误报 ----------
_COLLOQUIAL: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p) for p in (
        r"(累|困|饿|笑|吓|烦|热|冷|忙|撑|渴|愁|痛|痒|麻|憋|闷|懒|挤|吵|脏|臭|咸|酸|辣|甜|苦|贵|土|俗|油|腻|衰|霉|囧|晕|困)死[了呀哦嘛的]?",  # 补语"X死了"
        r"想死你[了嘛呀哦]?",             # 亲昵
        r"(笑|乐|烦|愁|累)不活[了呀哦]?",  # "笑不活了"
        r"(你|你们|他|她|它|ta)们?去?死(吧|啊|呀)?",  # 骂第三方
        r"死(记硬背|心塌地|皮赖脸|气沉沉|灰复燃|板眼)",
        r"(该|见|滚|讨)死(的|鬼)?",
        r"笑死",
    )
)

# ---------- 求助资源（前端卡片 / CLI 提示共用，单一真相源） ----------
CRISIS_RESOURCES: list[dict[str, str]] = [
    {"name": "全国统一心理援助热线", "contact": "12356", "hours": "24小时"},
    {"name": "北京心理危机研究与干预中心", "contact": "010-82951332", "hours": "24小时"},
    {"name": "希望24热线", "contact": "400-161-9995", "hours": "24小时"},
    {"name": "急救 / 报警", "contact": "120 / 110", "hours": "有紧急危险时"},
]

_GUIDANCE = (
    "【陪伴守则：用户可能正处于危机中】\n"
    "用户的话里有自伤/自杀意念或强烈的绝望信号。此刻请：\n"
    "1. 放下所有俏皮和玩笑，认真、温柔、直接地陪伴；先接住情绪（\"我在\"\"你愿意说出来我很庆幸\"）；\n"
    "2. 不评判、不说教、不给\"想开点\"式的话，更不要给任何指令式建议；\n"
    "3. 自然地告诉他：这样的痛苦不必一个人扛，心理援助热线（12356）24 小时都有专业的人接，"
    "愿意的话也可以找信得过的人陪在身边；\n"
    "4. 语气像握住手，不是念清单。长度适中，真诚比完整重要。"
)


def _clean(text: str) -> str:
    for pat in _COLLOQUIAL:
        text = pat.sub("口语", text)
    return text


def detect(text: str) -> dict | None:
    """识别消息中的危机信号；返回 {"level": "high"|"medium", "matched": [...]} 或 None。

    高危优先：只要命中任何高危模式即判 high（哪怕同时命中中危）。
    """
    cleaned = _clean(text or "")
    if not cleaned.strip():
        return None
    for level, patterns in (("high", _HIGH_PATTERNS), ("medium", _MEDIUM_PATTERNS)):
        matched = [p.pattern for p in patterns if p.search(cleaned)]
        if matched:
            return {"level": level, "matched": matched[:3]}
    return None


def is_high(hit: dict | None) -> bool:
    return bool(hit) and hit.get("level") == "high"


def resources() -> list[dict[str, str]]:
    """求助资源列表（接口返回用，勿让前端硬编码）。"""
    return [dict(r) for r in CRISIS_RESOURCES]


def hotline_line() -> str:
    """一行版求助信息（CLI 打印用）。"""
    return "全国心理援助热线 12356（24小时）｜北京 010-82951332｜希望24热线 400-161-9995｜紧急请拨 120/110"


def inject(prompt: str, hit: dict | None) -> str:
    """把陪伴守则注入给 ohmo 的输入（无危机信号时原样返回）。"""
    if not is_high(hit):
        return prompt
    return f"{_GUIDANCE}\n\n{prompt}"


def payload(hit: dict | None) -> dict | None:
    """附到聊天响应上的危机字段（前端渲染求助卡片的全部依据）。"""
    if hit is None:
        return None
    return {"level": hit["level"], "resources": resources()}
