#!/usr/bin/env python3
"""知识检索评测：把 skill 时代的选词探针改造成检索 hit@k 评测。

用法：
    python backend/scripts/eval_knowledge.py                 # 当前 provider（词法或语义）
    python backend/scripts/eval_knowledge.py --topk 5        # 看 hit@5
指标：
    hit@1 = top1 命中期望学科的比例；hit@k = top-k 内出现任一期望学科的比例。
基线对照（skill 渐进加载路线，DeepSeek 实测 27 条，2026-09）：
    精准命中 33% / 漏调 41% / 多调调偏 26%。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)  # backend/
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

os.environ.setdefault("KNOWLEDGE_MIN_SCORE", "-1")  # 评测看完整排序（dense 余弦可为负），不在检索器里截断
os.environ.pop("KNOWLEDGE_TOP_K", None)  # --topk 是唯一真相：别让环境变量悄悄盖掉命令行

# (用户话术, 期望学科集合——top-k 内出现任一即算命中)
CASES = [
    ("最近总在半夜想，人活着到底是为了什么", {"philosophy", "worldview"}),
    ("爷爷上个月走了，我一直不敢整理他的房间", {"philosophy", "worldview", "psychology"}),
    ("你说人是不是真的有自由意志，还是一切都是注定的", {"philosophy"}),
    ("两个offer纠结半个月了，一个钱多一个有意思，怎么选", {"thinking"}),
    ("我买了一堆课全囤着没学，怎么才能学进去", {"thinking"}),
    ("同事说我方案不行，我觉得他说得对又觉得不对，帮我捋捋", {"thinking"}),
    ("部门里人人都在卷，我准点下班就显得格格不入", {"humanities"}),
    ("每次刷短视频就停不下来，刷完更空虚，这是我大脑的问题吗", {"humanities", "psychology"}),
    ("我这样是不是原生家庭害的", {"humanities", "psychology"}),
    ("最近焦虑得睡不着，总觉得要出事", {"psychology"}),
    ("测出来我是INFP，是不是这辈子就这样了", {"psychology"}),
    ("感觉每天一睁眼就有十件事压过来，喘不过气", {"psychology"}),
    ("男朋友说吵架都是我作的，我该怎么跟他沟通", {"relationships", "psychology"}),
    ("新来的同事在领导面前给我穿小鞋，怎么办", {"relationships", "humanities"}),
    ("最近湿气重没精神，舌苔厚", {"tcm"}),
    ("帮我看看这周日适不适合签合同", {"divination"}),
    ("道德经里说的无为到底是什么意思", {"daoism", "worldview"}),
    ("领导让我背锅，我该忍还是该争", {"worldview", "relationships", "humanities"}),
    ("唉，最近好内耗", {"psychology"}),
    ("人为什么要有苦难？受这些苦到底有什么意义", {"philosophy", "worldview"}),
    ("要不要跟男朋友分手，我犹豫好久了", {"relationships", "thinking", "philosophy"}),
    ("你说AI到底有没有感情啊", {"humanities", "philosophy"}),
    ("看不懂当代艺术展，我是不是没文化", {"humanities"}),
    ("孔子说的仁到底是什么", {"worldview", "daoism"}),
    ("我觉得我活得像个机器人，每天上班下班睡觉", {"philosophy", "psychology", "humanities"}),
    ("想学个新技能提升自己但不知道从哪开始", {"thinking"}),
    ("每天都好累，感觉身体被掏空", {"tcm", "psychology"}),
]


def main() -> int:
    parser = argparse.ArgumentParser(description="知识检索评测")
    parser.add_argument("--topk", type=int, default=3)
    parser.add_argument(
        "--provider", choices=["auto", "semantic", "lexical"], default=None,
        help="覆盖 EMBEDDING_PROVIDER 做词法/语义对照（语义需先配好 EMBEDDING_* 并 build_index）",
    )
    args = parser.parse_args()

    if args.provider:
        os.environ["EMBEDDING_PROVIDER"] = args.provider

    from adapters.knowledge_retriever import LocalKnowledgeRetriever

    retriever = LocalKnowledgeRetriever.open()
    if retriever is None:
        print("[错误] 检索层关闭（KNOWLEDGE_RETRIEVAL=0 或语料缺失）")
        return 1

    print(f"评测：{len(CASES)} 条话术，hit@{args.topk}\n")
    print(f"{'话术':<26} {'top1 (score)':<34} hit")
    print("-" * 84)
    hit1 = hitk = 0
    for utt, expected in CASES:
        hits = retriever.search(utt, top_k=args.topk)
        domains = [h.domain for h in hits]
        ok1 = bool(hits and hits[0].domain in expected)
        okk = any(d in expected for d in domains)
        hit1 += ok1
        hitk += okk
        if hits:
            top = f"{hits[0].domain}/{hits[0].doc.rsplit('/',1)[-1][:20]} {hits[0].score:.2f}"
        else:
            top = "(无命中)"
        mark = "✅" if ok1 else ("🟡" if okk else "❌")
        print(f"{utt:<26} {top:<34} {mark}")
    n = len(CASES)
    print("-" * 84)
    print(f"hit@1: {hit1}/{n} = {hit1 / n:.0%}")
    print(f"hit@{args.topk}: {hitk}/{n} = {hitk / n:.0%}")
    print("\nskill 路线基线：精准命中 33%（漏调 41%，多调/调偏 26%）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
