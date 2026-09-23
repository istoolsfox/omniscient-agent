"""游戏终局洞察：按游戏生成"性格观察"并经 outbox 送达聊天。

每个游戏一份观察视角（对应《项目说明.md》"通过小游戏了解用户的观念"）：
- g2048 : 策略风格（守角/冒险、追分节奏、坚持度）
- snake : 风险偏好（贪食 vs 稳健、走位）
- gomoku : 思维风格（攻守、思考节奏、复盘）
- rps   : 出拳模式（连出、输后反应）
- rich  : 长线思维（经营选择、现金流、升级投入）
- love  : 恋爱思维（共情/真诚 vs 莽撞/冷淡、结局）
"""

from __future__ import annotations

from typing import Any

SYSTEM_PROMPT = """你是用户的个人 AI 伙伴 ohmo，刚陪用户玩完一局小游戏。

请根据对局数据输出 1~2 句轻松的性格观察，像朋友复盘调侃：
- 结合给出的"观察视角"聚焦一个最鲜明的点，不要面面俱到；
- 语气自然带点俏皮，不列表、不标题、不说"作为AI"、不过度解读；
- 直接输出这句话本身，30~70 字。"""

PERSPECTIVES: dict[str, str] = {
    "g2048": "观察视角：滑动方向习惯（是否固定套路）、合并风格（保守守角还是冒险乱凑）、"
             "分数与最大方块、坚持了多少步——看出策略性和耐心",
    "snake": "观察视角：吃了多少食物、长度峰值、死因（撞墙还是咬到自己）、存活时长——"
             "看出风险偏好（贪食冲长度 vs 稳健苟活）",
    "gomoku": "观察视角：胜负、总步数、平均每步思考时长（太快=直觉型，太慢=深思熟虑型）、"
              "是否悔棋——看出思维节奏与攻守风格",
    "rps": "观察视角：出拳序列（是否连出同一拳）、比分、AI 策略命中情况——看出行为模式",
    "rich": "观察视角：经营选择分布（进货/营业/宣传/升级）、期末净资产与店面等级、是否破产——"
            "看出长线思维与经营风格（囤货冒进还是稳健现金流）",
    "love": "观察视角：选择风格分布（共情/真诚/幽默 vs 莽撞/冷淡）、心动与信任值、结局——"
            "看出恋爱思维与共情方式",
}

# 各游戏 end 记录里值得喂给 LLM 的数据字段
_PAYLOAD_KEYS = ("score", "max_tile", "moves", "duration_s", "len_max", "death",
                 "winner", "user_score", "ai_score", "user_move_seq",
                 "think_ms_avg", "undo_count", "cause",
                 "net_worth", "level", "days", "profit", "ending",
                 "affection", "trust", "action_mix", "style_mix")


def build_payload(game: str, record: dict[str, Any]) -> str:
    """把终局记录压成给 LLM 的简报。"""
    perspective = PERSPECTIVES.get(game, "观察视角：行为模式")
    facts = {k: record[k] for k in _PAYLOAD_KEYS if k in record}
    if game == "rps":
        cn = {"rock": "石头", "scissors": "剪刀", "paper": "布"}
        facts["user_move_seq"] = " → ".join(cn.get(m, m) for m in record.get("user_move_seq", []))
    return (
        f"游戏: {game}\n"
        f"观察视角: {perspective}\n"
        f"终局数据: {facts}"
    )


def generate_game_insight(game: str, record: dict[str, Any], persona: str,
                          api_key: str, client: Any = None) -> str | None:
    """调用 LLM 生成洞察；失败返回 None（调用方静默跳过）。"""
    try:
        from config import getenv

        if client is None:
            from openai import OpenAI
            # 洞察在后台线程生成：挂死的上游必须能超时释放线程
            client = OpenAI(
                api_key=api_key,
                base_url=getenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1"),
                timeout=30, max_retries=1,
            )
        resp = client.chat.completions.create(
            model=getenv("CHAT_MODEL", "deepseek-ai/DeepSeek-V4-Flash"),
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"{build_payload(game, record)}\n\n{persona or '（暂无用户画像）'}"},
            ],
            temperature=0.9,
            max_tokens=140,
            extra_body={"thinking": {"type": "disabled"}},
        )
        choice = resp.choices[0] if getattr(resp, "choices", None) else None
        text = (getattr(choice.message, "content", None) or "").strip().strip('"')
        return text[:180] or None
    except Exception:
        return None
