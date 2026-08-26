"""从 Project Gutenberg 抓取公版中文古籍，落入 knowledge 语料库。

数据来源：awesome-public-datasets 推荐的 Project Gutenberg（公版书，license 无限制）。
每部古籍带出处头注释（Gutenberg ID + 原始 URL），供 RAG 分块时保留溯源。

用法：
    python backend/scripts/fetch_classics.py            # 全量抓取（已存在的跳过）
    python backend/scripts/install_knowledge.py         # 抓完重新分发到技能目录
"""

from __future__ import annotations

import sys
import time
import urllib.request
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)

# (gutenberg_id, 目标相对路径, 名称)
CLASSICS = [
    (7337, "daoism/references/classics/daodejing.txt", "道德經"),
    (23913, "daoism/references/classics/zhuangji-stories.txt", "莊子的故事"),
    (23839, "worldview/references/classics/lunyu.txt", "論語"),
    (25501, "divination/references/classics/yijing.txt", "易經"),
]

GUTENBERG_TXT = "https://www.gutenberg.org/ebooks/{gid}.txt.utf-8"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) omniscient-agent/0.3"}


def _fetch(gid: int, dest: Path, name: str) -> bool:
    if dest.exists() and dest.stat().st_size > 1000:
        print(f"  = {name} 已存在（{dest.stat().st_size} 字节），跳过")
        return True
    url = GUTENBERG_TXT.format(gid=gid)
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read()
    except OSError as exc:
        print(f"  ! {name} 抓取失败：{exc}")
        return False
    text = body.decode("utf-8", errors="replace")
    # 去掉 Gutenberg 头尾法律声明（正文从 *** START 到 *** END）
    start = text.find("*** START OF")
    end = text.find("*** END OF")
    if start != -1:
        start = text.find("\n", start) + 1
        text = text[start:end if end != -1 else None]
    header = (
        f"# {name}\n\n"
        f"> 来源：Project Gutenberg #{gid}（公有领域）\n"
        f"> 原文：{url}\n"
        f"> 用途：ohmo 知识库 RAG 语料，分块检索用\n\n---\n\n"
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(header + text.strip() + "\n", encoding="utf-8")
    print(f"  + {name} -> {dest}（{dest.stat().st_size} 字节）")
    return True


def main(argv: list[str] | None = None) -> int:
    base = Path(_BACKEND_DIR) / "knowledge"
    ok = True
    for gid, rel, name in CLASSICS:
        print(f"[{name}] Gutenberg #{gid}")
        ok = _fetch(gid, base / rel, name) and ok
        time.sleep(2)  # 对 Gutenberg 客气一点
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
