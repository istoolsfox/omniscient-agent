"""知识域权重 —— 每用户可调 / 可托付 AI 自适应的"参考度"旋钮（0~1）。

每个知识学科（tcm / daoism / philosophy…）一个 0~1 权重：检索得分乘以该学科的
**相对权重**参与排序——权重高的学科更容易被注入，0 等于"这门先不参考"。
两种模式：
- 手动（auto=False）：用户在设置面板自己拖动；
- 自适应（auto=True，缺省）：每轮对话按检索命中的学科自动微调——聊医学就
  抬 tcm、聊别的就轻轻放掉；用户不可手动改（服务端拒收，前端禁用）。

设计要点：
- 初始全员均一（0.5）；权重是**相对**语义：effective() 按最大值归一，
  全员相等时等效于"无权重"——绝不改变 min_score 的绝对校准。
- 自适应有下限 MIN（0.1）：权重归零的学科永远不会再被检索到、也就永远
  无法回升——下限保证任何学科都不会被自适应"饿死"。
- 纯策略（sanitize/effective/adapt）零 I/O 可穷举测试；持久化沿用 mood.py
  的模式（沙箱小文件 + 唯一临时名原子替换），自适应无 LLM 调用。
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

from config import knowledge_root

WEIGHTS_FILE = "knowledge/weights.json"
LOCK_FILE = "knowledge/.weights.lock"

DEFAULT_WEIGHT = 0.5   # 初始值：全员均一（相对语义下等于"不偏科"）
MIN_ADAPTED = 0.1      # 自适应下限：防某学科被永久饿死（见模块 docstring）
_ADAPT_UP = 0.12       # 命中学科向 1 靠拢的步长
_ADAPT_DOWN = 0.04     # 未命中学科向 MIN 衰减的步长（慢于上升：偏好稳定）

# 学科中文名（设置面板展示用）；新学科目录没配 label 时原样显示 key
DOMAIN_LABELS: dict[str, str] = {
    "philosophy": "哲学",
    "thinking": "思维方法",
    "humanities": "人文社科",
    "psychology": "心理学",
    "relationships": "亲密关系",
    "tcm": "中医养生",
    "daoism": "道教",
    "divination": "玄学命理",
    "worldview": "处世观",
}

_domain_cache: list[str] | None = None


def discover_domains() -> list[str]:
    """语料里的学科目录名（排序稳定；进程内缓存——部署即重启，语料视为静态）。"""
    global _domain_cache
    if _domain_cache is None:
        root = knowledge_root()
        try:
            _domain_cache = sorted(
                p.name for p in root.iterdir() if p.is_dir() and p.name != "index"
            )
        except OSError:
            _domain_cache = []
    return list(_domain_cache)


def label_of(domain: str) -> str:
    return DOMAIN_LABELS.get(domain, domain)


@dataclass
class WeightPrefs:
    """一个用户的知识域权重状态（持久化在 <沙箱>/knowledge/weights.json）。"""

    auto: bool = True
    values: dict[str, float] = field(default_factory=dict)


def sanitize(values: dict) -> dict[str, float]:
    """任意输入 → 合法权重表：只留已知学科、钳到 [0,1]、丢弃非有限数、缺的补默认。"""
    domains = discover_domains()
    out: dict[str, float] = {}
    for d in domains:
        try:
            v = float(values.get(d)) if values and d in values else DEFAULT_WEIGHT
        except (TypeError, ValueError):
            v = DEFAULT_WEIGHT
        if not math.isfinite(v):
            v = DEFAULT_WEIGHT
        out[d] = min(1.0, max(0.0, v))
    return out


def effective(weights: dict[str, float]) -> dict[str, float]:
    """相对权重：除以最大值。全员相等 → 全 1.0（中性，不碰 min_score 校准）。"""
    top = max(weights.values(), default=0.0)
    if top <= 0.0:
        return {k: 0.0 for k in weights}  # 全零 = 用户明确不要任何知识注入
    return {k: v / top for k, v in weights.items()}


def adapt(values: dict[str, float], hit_domains: list[str]) -> dict[str, float]:
    """按本轮检索命中的学科微调（纯函数）。

    命中的向 1 靠拢，未命中的向 MIN 缓慢衰减；无命中原样返回（沉默不漂移）。
    """
    if not hit_domains:
        return dict(values)
    matched = {d for d in hit_domains if d in values}
    out: dict[str, float] = {}
    for k, v in values.items():
        if k in matched:
            out[k] = v + _ADAPT_UP * (1.0 - v)
        else:
            out[k] = MIN_ADAPTED + (v - MIN_ADAPTED) * (1.0 - _ADAPT_DOWN)
        out[k] = min(1.0, max(MIN_ADAPTED, out[k]))
    return out


def load(user_home: Path) -> WeightPrefs:
    """读取并校验；文件缺失/损坏/学科增删后一律回到合法状态。"""
    prefs = WeightPrefs(auto=True, values=sanitize({}))
    try:
        data = json.loads((user_home / WEIGHTS_FILE).read_text(encoding="utf-8"))
        prefs.auto = bool(data.get("auto", True))
        prefs.values = sanitize(data.get("values") or {})
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        pass
    return prefs


def save(user_home: Path, prefs: WeightPrefs) -> None:
    path = user_home / WEIGHTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(
        json.dumps({"auto": prefs.auto, "values": prefs.values}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _adapt_job(user_home: Path, hit_domains: list[str]) -> None:
    """自适应落盘（同步核心，供测试直调）：非 auto 模式不动用户的设置。

    读改写全程持锁：连发的几条消息各自 spawn 的自适应线程若不互斥，
    会全部读到同一初值、互相覆盖——5 轮医学对话只剩 1 轮生效。
    """
    with state_lock(user_home):
        prefs = load(user_home)
        if not prefs.auto:
            return
        prefs.values = adapt(prefs.values, hit_domains)
        save(user_home, prefs)


def update(user_home: Path, *, auto: bool | None = None,
           values: dict | None = None) -> WeightPrefs:
    """设置面板的原子写入口：锁定读改写，返回更新后的状态。"""
    with state_lock(user_home):
        prefs = load(user_home)
        if auto is not None:
            prefs.auto = auto
        if values is not None:
            prefs.values = sanitize(values)
        save(user_home, prefs)
        return prefs


@contextlib.contextmanager
def state_lock(user_home: Path):
    """跨进程/跨线程互斥（flock，与 mood.state_lock 同款）。

    无 fcntl 的平台退化为无锁——个人部署单机单进程可接受。
    """
    path = user_home / LOCK_FILE
    fh = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        import fcntl

        fh = open(path, "a+")
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    except (ImportError, OSError):
        yield  # 锁不可用：降级无锁（与 mood 同策略，增强项不该因此失败）
    finally:
        if fh is not None and not fh.closed:
            try:
                fh.close()
            except OSError:
                pass


def adapt_async(user_home: Path, hit_domains: list[str]) -> None:
    """后台线程执行自适应（文件读写毫秒级，失败静默——增强项不拖累回复）。

    走 core.bgtasks 有上限派发：突发流量下不再线程每事件无界 spawn。"""
    if not hit_domains:
        return
    from core.bgtasks import spawn as spawn_bg

    spawn_bg(_adapt_job, args=(user_home, list(hit_domains)), name="knowledge-weights")
