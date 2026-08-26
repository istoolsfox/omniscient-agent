"""Wikidata 实体查询工具——多学科问答的知识骨架。

数据源：Wikidata（CC0，awesome-public-datasets NaturalLanguage 分类推荐）。
用途：实体消歧与背景事实（穴位/哲学家/历史人物/卦名/茶叶……带中文标签），
作为各学科 skill 的通用事实层；不做对话生成。

用法：
    from wikidata import search_entity, entity_info, sparql

    python3 backend/wikidata.py 王阳明     # 命令行查实体

注意 Wikidata Query Service 要求自定义 User-Agent，勿用默认。
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

_API = "https://www.wikidata.org/w/api.php"
_SPARQL = "https://query.wikidata.org/sparql"
_UA = {"User-Agent": "omniscient-agent/0.3 (wikidata lookup)"}


def _get_json(url: str, timeout: int = 20) -> Any:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def search_entity(term: str, lang: str = "zh", limit: int = 5) -> list[dict]:
    """按名称搜索实体，返回 [{id, label, description}]。"""
    qs = urllib.parse.urlencode({
        "action": "wbsearchentities", "search": term, "language": lang,
        "uselang": lang, "format": "json", "limit": limit,
    })
    try:
        data = _get_json(f"{_API}?{qs}")
    except (OSError, ValueError):
        return []
    return [
        {"id": it.get("id", ""), "label": it.get("label", ""),
         "description": it.get("description", "")}
        for it in data.get("search") or []
    ]


def entity_info(qid: str, lang: str = "zh") -> dict:
    """取单个实体的标签与描述。"""
    qs = urllib.parse.urlencode({
        "action": "wbgetentities", "ids": qid, "props": "labels|descriptions",
        "languages": f"{lang}|en", "format": "json",
    })
    try:
        data = _get_json(f"{_API}?{qs}")
    except (OSError, ValueError):
        return {}
    ent = (data.get("entities") or {}).get(qid) or {}
    labels, descs = ent.get("labels") or {}, ent.get("descriptions") or {}

    def pick(section: dict) -> str:
        return (section.get(lang) or section.get("en") or {}).get("value", "")

    return {"id": qid, "label": pick(labels), "description": pick(descs)}


def sparql(query: str, timeout: int = 30) -> list[dict]:
    """执行 SPARQL 查询，返回绑定为 {变量: 值} 的列表。"""
    qs = urllib.parse.urlencode({"query": query, "format": "json"})
    try:
        data = _get_json(f"{_SPARQL}?{qs}", timeout=timeout)
    except (OSError, ValueError):
        return []
    bindings = (data.get("results") or {}).get("bindings") or []
    return [
        {k: v.get("value", "") for k, v in row.items()} for row in bindings
    ]


def describe_term(term: str, lang: str = "zh") -> str:
    """一步到位：搜索并格式化前几个候选实体的简介。"""
    hits = search_entity(term, lang=lang)
    if not hits:
        return "（没找到相关实体）"
    lines = []
    for h in hits:
        desc = f"：{h['description']}" if h["description"] else ""
        lines.append(f"- {h['id']} {h['label']}{desc}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    print(describe_term(" ".join(argv)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
