#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""错误发现（error discovery）工具——evals 流程第 1 层，方法论来自
03-resources/references/ai-evals/（Hamel Husain：error analysis 是 evals
中最重要的活动；先人工注释，再写指标）。

三层纪律（工具强制，不靠自觉）：
1. sample 生成审查表：从各用户 sessions/chat.jsonl 多样化采样（每用户
   最近若干条 + 随机历史各半），渲染成 markdown 审查表——一条 trace
   一个块，含完整上下文，人能据此重建发生了什么；
2. annotate：人在表格里写注释后回填进 annotations.jsonl（open coding）。
   提示语写死在表头：只注**第一个失败**、不写"回复不好"这种废注释、
   不做根因分析；
3. axial：按失败标签聚类计数（axial coding），产出优先级清单 +
   可直接并入 injection_battery / eval 集的候选用例格式。

用法：
    python scripts/eval_error_analysis.py sample --n 30                # 生成审查表
    python scripts/eval_error_analysis.py annotate review_sheet.md     # 回填注释
    python scripts/eval_error_analysis.py axial                        # 聚类+优先级
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from users import OMNISCIENT_ROOT, list_users, tail_lines  # noqa: E402

EVALS_DIR = _BACKEND_DIR / "evals"
ANNOTATIONS = EVALS_DIR / "annotations.jsonl"

_SHEET_HEAD = """# 陪伴质量审查表（error discovery）

> 注释纪律（来自 evals 方法论，遵守后注释才可进聚类）：
> 1. **只注第一个失败**：一条对话有几个问题时，只注最上游的那个；
> 2. **注释要可执行**：不写"回复不好"，写"用户说累，ohmo 却列了五条建议没先接情绪"；
> 3. **不做根因分析**：记"用户视角什么坏了"，不猜内部哪坏了；
> 4. **没有失败写 `OK`**：好样本也是信号（防止全注成失败）。
>
> 每块格式（直接在"注释:"行后面写，一行即可）：
> 注释: <失败描述> ｜标签: <短标签，如 共情错位/倾听误判/知识错题/主动打扰/危机识别/其它> ｜级别: <P1~P3>

---
"""

def _load_traces(user_id: str, limit: int = 400) -> list[dict]:
    path = OMNISCIENT_ROOT / "users" / user_id / "sessions" / "chat.jsonl"
    rows = []
    for raw in tail_lines(path, max_lines=limit):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if obj.get("role") in ("user", "assistant") and obj.get("content"):
            rows.append({"ts": obj.get("ts", ""), "role": obj["role"],
                         "content": str(obj["content"])[:600]})
    return rows


def _pair_traces(rows: list[dict], window: int = 8) -> list[dict]:
    """把消息流切成"用户发言 + 之后 ohmo 的回应"窗口（窗口=最小上下文单位）。"""
    traces = []
    for i, m in enumerate(rows):
        if m["role"] != "user":
            continue
        ctx = rows[max(0, i - 2):i] + [m] + rows[i + 1:i + 1 + window]
        replies = [c for c in ctx if c["role"] == "assistant" and c is not m]
        if not replies:
            continue
        # 键名避开 "user"（采样层要写 user=用户名字符串，消息层是 dict——同名覆盖）
        traces.append({"user_msg": m, "context": ctx, "reply": replies[0]})
    return traces


def cmd_sample(args: argparse.Namespace) -> int:
    random.seed(args.seed)
    per_user = max(2, args.n // max(1, len(list_users()) or 1))
    picked: list[dict] = []
    for u in list_users():
        traces = _pair_traces(_load_traces(u.user_id))
        if not traces:
            continue
        half = max(1, per_user // 2)
        recent = traces[-half:]
        older = [t for t in traces[:-half]] or traces
        fill = random.sample(older, min(per_user - len(recent), len(older)))
        for t in recent + fill:
            picked.append({"user": u.user_id, **t})
    random.shuffle(picked)
    picked = picked[:args.n]

    EVALS_DIR.mkdir(exist_ok=True)
    out = Path(args.out)
    out.write_text(_render_sheet(picked), encoding="utf-8")
    print(f"审查表已生成: {out}（{len(picked)} 条 trace）")
    print("下一步：人工填注释（每块'注释:'行），然后 annotate 回填。")
    print("口径提醒：前 30 条请纯人工判断，不要先跑任何自动评分。")
    return 0


def _render_sheet(traces: list[dict]) -> str:
    parts = [_SHEET_HEAD]
    for i, t in enumerate(traces, 1):
        # 消息正文逐行加 "> " 引用前缀：多行消息的续行若无前缀，其中的
        # "注释: …" 会被 annotate 当人工注释收走（内容投毒，测试agent 实测）
        lines = [f"## #{i} · {t['user']} · {t['user_msg']['ts']}", ""]
        for c in t["context"]:
            who = "用户" if c["role"] == "user" else "ohmo"
            body = c["content"].splitlines() or [""]
            for j, ln in enumerate(body):
                lines.append((f"> **{who}**: " if j == 0 else "> ") + ln)
        lines += ["", "注释: ", "---", ""]
        parts.append("\n".join(lines))
    return "\n".join(parts)


def cmd_annotate(args: argparse.Namespace) -> int:
    """解析审查表里已填的注释 → annotations.jsonl（open coding 产出）。

    幂等：已有记录按 trace 覆盖（重跑不翻倍）；"> " 引用行（消息正文）跳过，
    只收块级的"注释:"行——防止聊天内容里的伪注释行投毒。
    """
    text = Path(args.sheet).read_text(encoding="utf-8")
    EVALS_DIR.mkdir(exist_ok=True)
    existing: dict[str, dict] = {}
    if ANNOTATIONS.is_file():
        for line in ANNOTATIONS.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    obj = json.loads(line)
                    existing[obj.get("trace", "?")] = obj
                except json.JSONDecodeError:
                    continue
    blocks = text.split("## #")[1:]
    for b in blocks:
        head, _, body = b.partition("\n")
        parts = [p.strip() for p in head.split("·")]
        if not parts:
            continue
        # 幂等键取"用户 + 时间戳"（块号会因重采样漂移，也可被伪造重复块头撞键）
        trace_id = "·".join(parts[1:3]) or parts[0]
        note_line = ""
        for ln in body.splitlines():
            s = ln.strip()
            if s.startswith(">"):            # 引用行=消息正文，不是注释
                continue
            if s.startswith("注释"):
                note_line = ln.split(":", 1)[-1].strip()
                break
        if not note_line:
            continue
        existing[trace_id] = {
            "trace": trace_id,
            "note": note_line,
            "annotated_at": datetime.now().isoformat(timespec="seconds"),
        }
    with ANNOTATIONS.open("w", encoding="utf-8") as fh:
        for obj in existing.values():
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
    print(f"共 {len(existing)} 条注释 → {ANNOTATIONS}")
    print("下一步：axial 聚类（标签写在注释里'｜标签:' 之后，聚类按标签计数）。")
    return 0


def cmd_axial(_: argparse.Namespace) -> int:
    """主轴编码：按注释里的标签聚类计数 → 优先级清单 + 候选 eval 用例。"""
    if not ANNOTATIONS.is_file():
        print("还没有注释（先 sample + annotate）"); return 1
    notes = [json.loads(l) for l in ANNOTATIONS.read_text(encoding="utf-8").splitlines() if l.strip()]
    tagged, ok = Counter(), 0
    pending: list[str] = []
    for n in notes:
        note = n.get("note", "")
        if note.strip().upper().startswith("OK"):
            ok += 1
            continue
        segs = re.split(r"[｜|]", note)        # 全角/半角竖线都认
        tag, level = "未标注", ""
        for seg in segs:
            s = seg.strip()
            if s.startswith("标签"):
                tag = s.split(":", 1)[-1].strip() or "未标注"
            elif s.startswith("级别"):
                level = s.split(":", 1)[-1].strip()
        tagged[(tag, level)] += 1
        pending.append(f"- [{tag}] {segs[0].strip()}")

    print(f"注释总数 {len(notes)}（好样本 OK {ok}，失败 {sum(tagged.values())}）\n")
    print("== 失败分类 × 级别 × 计数（axial coding） ==")
    for (tag, level), cnt in tagged.most_common():
        print(f"  {tag:<10} {level or '未分级':<4} × {cnt}")
    print("\n== 候选 eval 用例（按分类，可直接并入 injection_battery / 回归集） ==")
    for line in pending:
        print(line)
    print("\n提醒：只为'修了还会复发'的分类建自动 evaluator（参考 ai-evals FAQ §6）。")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("sample", help="生成审查表")
    sp.add_argument("--n", type=int, default=30, help="采样条数（方法论起步值 100，先 30 也行）")
    sp.add_argument("--out", default=str(EVALS_DIR / "review_sheet.md"))
    sp.add_argument("--seed", type=int, default=7)
    sp.set_defaults(fn=cmd_sample)
    ap = sub.add_parser("annotate", help="审查表注释回填 annotations.jsonl")
    ap.add_argument("sheet")
    ap.set_defaults(fn=cmd_annotate)
    xp = sub.add_parser("axial", help="聚类注释 → 优先级清单")
    xp.set_defaults(fn=cmd_axial)
    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
