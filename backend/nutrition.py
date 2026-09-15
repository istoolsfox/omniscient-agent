"""食物营养查询客户端——让养生建议有硬数字支撑。

数据源（awesome-public-datasets Healthcare/Agriculture 分类推荐）：
1. Open Food Facts：免 key，覆盖包装食品（奶茶/可乐/零食），默认首选；
2. USDA FoodData Central：需 FDC_API_KEY（免费申请），作为补充事实源。

用法：
    from nutrition import lookup
    items = lookup("珍珠奶茶")

    python3 backend/nutrition.py 可乐        # 命令行直接查

只做检索与数字呈现，不做健康结论；营养结论交给 ohmo 结合 tcm 知识说人话。
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

_OFF_SEARCH = (
    "https://world.openfoodfacts.org/cgi/search.pl?{qs}"
)
_FDC_SEARCH = "https://api.nal.usda.gov/fdc/v1/foods/search?{qs}"
_UA = {"User-Agent": "omniscient-agent/0.3 (nutrition lookup)"}

_NUTRIENTS = ("energy-kcal_100g", "sugars_100g", "fat_100g", "proteins_100g",
              "caffeine_100g", "salt_100g", "fiber_100g")
_CN = {
    "energy-kcal_100g": "热量(kcal/100g)", "sugars_100g": "糖(g/100g)",
    "fat_100g": "脂肪(g/100g)", "proteins_100g": "蛋白质(g/100g)",
    "caffeine_100g": "咖啡因(mg/100g)", "salt_100g": "盐(g/100g)",
    "fiber_100g": "纤维(g/100g)",
}


def _get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _fmt_value(key: str, value: Any) -> str | None:
    """归一化数值：OFF 的 caffeine 单位是 mg，其余按字段名自带单位。"""
    try:
        num = round(float(value), 1)
    except (TypeError, ValueError):
        return None
    if num == 0:
        return None
    return f"{num:g}"


def _parse_off_product(p: dict) -> dict | None:
    nutriments = p.get("nutriments") or {}
    values = {}
    for key in _NUTRIENTS:
        text = _fmt_value(key, nutriments.get(key))
        if text is not None:
            values[_CN[key]] = text
    name = p.get("product_name_zh") or p.get("product_name") or ""
    if not name or not values:
        return None
    return {
        "source": "openfoodfacts",
        "name": name,
        "brands": p.get("brands") or "",
        "serving": p.get("serving_size") or "",
        "values": values,
    }


def search_off(query: str, limit: int = 5) -> list[dict]:
    qs = urllib.parse.urlencode({
        "search_terms": query, "search_simple": 1, "action": "process",
        "json": 1, "page_size": limit * 2,
        # 注意：cgi/search.pl 不支持 fields 过滤参数，加了会返回空结果
    })
    try:
        data = _get_json(_OFF_SEARCH.format(qs=qs))
    except (OSError, ValueError):
        return []
    products = data.get("products") if isinstance(data, dict) else None
    out = []
    for p in products or []:
        item = _parse_off_product(p)
        if item:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def search_fdc(query: str, limit: int = 5, api_key: str = "") -> list[dict]:
    if not api_key:
        return []
    # dataType 必须是逗号串，不能是 list——urlencode(list) 会编码出字面量
    # "['Foundation,...']"，USDA 直接 400，兜底静默失效
    qs = urllib.parse.urlencode({
        "api_key": api_key, "query": query, "pageSize": limit,
        "dataType": "Foundation,SR Legacy,Survey (FNDDS)",
    })
    try:
        data = _get_json(_FDC_SEARCH.format(qs=qs))
    except (OSError, ValueError):
        return []
    out = []
    for food in data.get("foods") or []:
        values = {}
        for n in food.get("foodNutrients") or []:
            name = str(n.get("nutrientName") or "")
            unit = str(n.get("unitName") or "").upper()
            value = n.get("value")
            try:
                num = round(float(value), 1)
            except (TypeError, ValueError):
                continue  # 该营养项缺数值：跳过这条，不能让 TypeError 冒出兜底链路
            if name.startswith("Energy") and unit == "KCAL":
                values["热量(kcal/100g)"] = f"{num:g}"
            elif "Sugars" in name and unit == "G":
                values["糖(g/100g)"] = f"{num:g}"
            elif name == "Total lipid (fat)" and unit == "G":
                values["脂肪(g/100g)"] = f"{num:g}"
        desc = food.get("description") or ""
        if desc and values:
            out.append({"source": "usda_fdc", "name": desc,
                        "brands": "", "serving": "", "values": values})
    return out


def lookup(query: str, limit: int = 5, *, fdc_api_key: str = "") -> list[dict]:
    """OFF 优先，空结果且配置了 FDC key 时补查 USDA。"""
    items = search_off(query, limit)
    if not items:
        items = search_fdc(query, limit, api_key=fdc_api_key)
    return items


def format_items(items: list[dict]) -> str:
    if not items:
        return "（没查到数据）"
    lines = []
    for it in items:
        head = it["name"] + (f"（{it['brands']}）" if it["brands"] else "")
        kv = "，".join(f"{k} {v}" for k, v in it["values"].items())
        serving = f"，每份 {it['serving']}" if it["serving"] else ""
        lines.append(f"- {head}{serving}：{kv}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    query = " ".join(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from config import getenv

    items = lookup(query, fdc_api_key=getenv("FDC_API_KEY"))
    print(format_items(items))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
