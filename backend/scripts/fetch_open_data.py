"""抓取 awesome-public-datasets 清单中可直接落库的开放数据集。

当前收录：
1. BaZi Nayin 八字纳音三十术语（CC-BY 4.0）—— Shann5/bazi-nayin
2. Chinese Tea Dataset 136 款中国茶（教育/非商业用途，需署名）—— chinatea.house

JSON 存原始结构化数据（供 RAG 分块），同时生成模型易读的 MD 索引。

用法：
    python backend/scripts/fetch_open_data.py
    python backend/scripts/install_knowledge.py   # 之后重新分发到技能目录
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

_BACKEND_DIR = str(Path(__file__).resolve().parent.parent)
KNOWLEDGE = Path(_BACKEND_DIR) / "knowledge"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh) omniscient-agent/0.3"}

NAYIN_URL = "https://raw.githubusercontent.com/Shann5/bazi-nayin/main/data/nayin.json"
TEA_URL = "https://chinatea.house/data/chinese-tea-dataset.json"


def _get_json(url: str) -> list | dict:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _save(url: str, dest: Path, name: str, license_note: str,
          md_rows_fn) -> bool:
    try:
        data = _get_json(url)
    except OSError as exc:
        print(f"  ! {name} 抓取失败：{exc}")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    header = (
        f"# {name}\n\n"
        f"> 来源：{url}\n> 许可：{license_note}\n\n---\n\n"
    )
    rows = md_rows_fn(data)
    dest.with_suffix(".md").write_text(header + rows, encoding="utf-8")
    size = len(data) if isinstance(data, list) else len(data.get("teas", []))
    print(f"  + {name} -> {dest}（{size} 条）")
    return True


def _nayin_md(data: list[dict]) -> str:
    lines = ["| 干支对 | 纳音 | 五行 | 英译 |", "|---|---|---|---|"]
    for row in data:
        gz = " · ".join(row.get("ganzhi", []))
        lines.append(f"| {gz} | {row['hanzi']}（{row.get('pinyin','')}） "
                     f"| {row.get('element','')} | {row.get('english','')} |")
    return "\n".join(lines) + "\n"


def _tea_md(data: dict) -> str:
    teas = data.get("teas", [])
    lines = ["| 茶 | 类别 | 产地 | 咖啡因 | 发酵度 | 风味 |",
             "|---|---|---|---|---|---|"]
    for t in teas:
        ox = t.get("oxidation_level")
        ox = f"{int(ox * 100)}%" if isinstance(ox, (int, float)) else "-"
        lines.append(
            f"| {t.get('name_zh', '')}（{t.get('name_en', '')}） "
            f"| {t.get('category', '')} | {t.get('region', '')} "
            f"| {t.get('caffeine_level', '')} | {ox} "
            f"| {t.get('flavor_primary', '')} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ok = True
    print("[八字纳音] BaZi Nayin（CC-BY 4.0）")
    ok = _save(NAYIN_URL,
               KNOWLEDGE / "divination/references/data/nayin.json",
               "八字纳音三十术语", "CC-BY 4.0（Shann5/bazi-nayin）",
               _nayin_md) and ok
    print("[中国茶] Chinese Tea Dataset（教育/非商业，署名 China Tea House）")
    ok = _save(TEA_URL,
               KNOWLEDGE / "tcm/references/data/chinese-tea.json",
               "中国茶数据集 136 款", "仅教育/非商业用途，署名 China Tea House",
               _tea_md) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
