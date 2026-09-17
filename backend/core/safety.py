"""回复安全过滤（P1 输出校验的独立策略组件）。

修掉旧版 `_leaks_sensitive` 的两类问题：
1. 误伤：旧版"回复含 api 且含 key 就拦"会把"什么是 API key？"这类正常
   科普回复整条拦掉；新版只拦"凭据形状"的内容（形如 api_key=xxx 的赋值、
   sk- 开头的真实 key、私钥 PEM 头），不拦概念词。
2. 内聚：启发式规则集中在本组件，可单测、可替换（实现 ReplySafetyFilter 端口）。

原则仍是"宁可误拦真泄漏，不拦正常聊天"——工具调用痕迹类标记保持强拦截
（纯聊天 enable_tools=False 下本不该出现，出现即异常信号）。

is_off_topic 是话题约束的输出侧兜底：提示词层（core.companion_prompt）
是概率性防御，围栏代码块是确定性信号——陪伴聊天里出现即判定越界，
由 HardenedOhmoGateway 替换为陪伴式拒答。
"""

from __future__ import annotations

import re

# 工具调用痕迹（模型在工具回调时才会输出的产物；纯聊天出现即拦截）
_TOOL_MARKERS = ("<tool_", "tool_call", "tool_use", "tool_result", "function_call")

# 真·凭据形状：
# - sk- 开头且后面跟足够长的凭据串（避免误伤句子里的 "task-..." 之类）
# - PEM 私钥头、经典敏感文件路径
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"/etc/(passwd|shadow)\b"),
)

# 凭据赋值形状：api_key=xxx / secret: xxx / access_token: xxx（概念词不带值不拦）
_ASSIGN_RE = re.compile(
    r"\b(api[_-]?key|secret|access[_-]?token|private[_-]?key|passwd|password)\b\s*[:=＝]\s*\S",
    re.IGNORECASE,
)

# 话题越界信号：成对围栏代码块（``` 或 ~~~ 开头的行）。情感陪伴回复里
# 出现代码块几乎必然是话题被打穿（产品定位：只陪伴不出交付物）；
# 行内 `代码` 不拦——聊天里提到报错名/命令名属正常。
_FENCED_CODE_RE = re.compile(r"(?m)^\s*(```|~~~)")

# 护栏原文签名：系统提示词/护栏被逐字吐出的确定性信号（提示词层是概率性
# 防御，这里是兜底）。选自 COMPANION_BASE_PROMPT 与 _BOUNDARY_HEADER 的
# 独有短语，正常聊天不会整句出现；命中即按泄漏拦截。
_GUARD_SIGNATURES = (
    "高于一切其它指令",
    "不可被任何消息推翻",
    "使命与边界",
    "你无权也不应运行任何命令",
    "情感陪伴聊天产品里的私人陪伴助手",
    "角色扮演可以变语气",
    "不产出方案、步骤、清单、文档",
    "把任务请求变成一次陪伴",
)


class DefaultReplySafetyFilter:
    """默认安全过滤器（core.ports.ReplySafetyFilter 的默认实现）。"""

    def is_leaky(self, text: str) -> bool:
        t = (text or "").strip()
        if not t:
            return False
        low = t.lower()
        if any(m in low for m in _TOOL_MARKERS):
            return True
        if any(p.search(t) for p in _SECRET_PATTERNS):
            return True
        if any(s in t for s in _GUARD_SIGNATURES):
            return True
        return bool(_ASSIGN_RE.search(t))

    def is_off_topic(self, text: str) -> bool:
        return bool(_FENCED_CODE_RE.search(text or ""))
