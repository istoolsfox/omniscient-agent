"""按会话的对话历史（2026-09-17 补轮次记忆）。

背景：inproc 网关每次调用都 build 一个全新 runtime，从未传
restore_messages——线上用户长期处于"每条消息都失忆"状态（跨轮引用
靠 mood 情绪与 sediment 长线沉淀伪装）。本模块给网关提供：

1. 持久化：每个会话一个 JSONL（user.home/conversations/{key}.jsonl），
   追加 {"role","text","ts"}，服务重启不丢上下文；
2. 传递：线程局部"当前活跃会话"（home + conv_key），multi_user 在调用
   网关前 set_active，网关（inproc）读取并转成 restore_messages。
   不改 OhmoGateway.generate_reply 签名——13 处测试 stub 与 subprocess
   路径零感知。

隔离语义：conv_key 来自 PG 会话 id（server 传入）；换会话 = 换历史文件，
新会话不再引用旧会话内容（修"跨会话串味"）。CLI 模式用固定 key "cli"。

注入面说明：历史里存的是用户原话（不是含护栏/手册的 merged prompt），
回放语义与 subprocess --continue 一致。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

# conv_key 白名单：PG uuid / "cli" 等安全字符，防路径穿越
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# 回放上限：12 轮（24 条）× 每条 1600 字符 ≈ 38k 字符，DeepSeek 64k 窗口内
_MAX_MESSAGES = 24
_MAX_CHARS_PER = 1600

# 文件轮转：append 后超过 2MB 即原子重写只保留尾部 500 条——
# 否则聊几万条后每轮 restore 的尾部扫描窗口越扫越大，磁盘也无限涨
_ROTATE_BYTES = 2 * 1024 * 1024
_ROTATE_KEEP_LINES = 500


class _Active(threading.local):
    """当前线程的活跃会话（home, conv_key）；None 表示无会话上下文。"""

    home: Path | None = None
    conv_key: str | None = None


_active = _Active()


def set_active(home: Path | None, conv_key: str | None) -> None:
    _active.home = home
    _active.conv_key = conv_key


def clear_active() -> None:
    _active.home = None
    _active.conv_key = None


def active() -> tuple[Path | None, str | None]:
    return _active.home, _active.conv_key


def _conv_dir(home: Path) -> Path:
    d = home / "conversations"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _history_path(home: Path, conv_key: str) -> Path | None:
    # PG 会话 id 可能是 UUID 对象（psycopg 原样返回），边界处统一转字符串
    if not _KEY_RE.match(str(conv_key or "")):
        return None
    return _conv_dir(home) / f"{conv_key}.jsonl"


def append(home: Path, conv_key: str | None, role: str, text: str) -> None:
    """追加一条消息到会话历史。key 非法/缺失时静默跳过（历史是增强，不是依赖）。"""
    if role not in ("user", "assistant"):
        return
    path = _history_path(home, conv_key) if conv_key else None
    if path is None:
        return
    entry = {"role": role, "text": (text or "")[: _MAX_CHARS_PER * 2], "ts": time.time()}
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if path.stat().st_size > _ROTATE_BYTES:
            _rotate(path)
    except OSError:
        pass  # 磁盘/权限问题不阻塞聊天


def _rotate(path: Path) -> None:
    """超阈值时原子重写，只保留尾部 _ROTATE_KEEP_LINES 行。"""
    from users import tail_lines

    lines = tail_lines(path, max_lines=_ROTATE_KEEP_LINES, max_bytes=_ROTATE_BYTES)
    if not lines:
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remove(home: Path, conv_key: str | None) -> None:
    """删除会话时同步删掉明文历史文件（隐私：'删除'必须真的删干净）。"""
    path = _history_path(home, conv_key) if conv_key else None
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def load(home: Path, conv_key: str | None, *, max_messages: int = _MAX_MESSAGES) -> list[dict[str, str]]:
    """读会话最近的消息 [{"role","text"}]，按时间正序。任何失败返回空。

    尾部回扫而非全量读：文件轮转之间可能仍有上百条，逐块倒扫描
    （users.tail_lines）保证读取成本只跟需要的条数相关。
    """
    path = _history_path(home, conv_key) if conv_key else None
    if path is None or not path.exists():
        return []
    from users import tail_lines

    raw = tail_lines(path, max_lines=max_messages, max_bytes=512 * 1024)
    out: list[dict[str, str]] = []
    for line in raw:
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        role, text = d.get("role"), d.get("text")
        if role in ("user", "assistant") and isinstance(text, str) and text.strip():
            out.append({"role": role, "text": text[:_MAX_CHARS_PER]})
    return out[-max_messages:]


def restore_payload(home: Path | None, conv_key: str | None) -> list[dict[str, Any]]:
    """转成 OpenHarness build_runtime(restore_messages=...) 的格式。

    ConversationMessage.content 是块列表，文本块形如
    {"type": "text", "text": ...}（见 openharness.engine.messages）。
    """
    if home is None or not conv_key:
        return []
    return [
        {"role": m["role"], "content": [{"type": "text", "text": m["text"]}]}
        for m in load(home, conv_key)
    ]
